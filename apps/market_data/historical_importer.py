"""Historical crypto dataset importer (Binance Vision archives + local CSV/Parquet).

Loads OHLCV candles, settled funding rates, and hourly-downsampled Open Interest
into Nautilus models (`Candle`, `FundingHistory`, `OpenInterestHistory`) using
pure Python + `requests` (zero heavy dependencies required).
"""

from __future__ import annotations

import csv
import io
import logging
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

import requests
from django.conf import settings
from django.utils import timezone as django_timezone

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import Candle, FundingHistory, OpenInterestHistory

logger = logging.getLogger(__name__)

SCHEMA_INGESTION_VERSION = "candle-contract-v1"
BINANCE_VISION_BASE = 'https://data.binance.vision/data/futures/um'


def _candle_writer_integration_enabled() -> bool:
    return bool(getattr(settings, "MDF_CANDLE_WRITER_INTEGRATION_ENABLED", False))


def _funding_writer_integration_enabled() -> bool:
    return bool(getattr(settings, "MDF_FUNDING_WRITER_INTEGRATION_ENABLED", False))


def _oi_writer_integration_enabled() -> bool:
    return bool(getattr(settings, "MDF_OI_WRITER_INTEGRATION_ENABLED", False))


def _require_explicit_utc_times(evaluation_time, collection_timestamp):
    from apps.market_data.funding_contract import is_utc_aware

    if evaluation_time is None or collection_timestamp is None:
        raise ValueError(
            "explicit UTC evaluation_time and collection_timestamp are required "
            "for the funding contract route"
        )
    if not is_utc_aware(evaluation_time) or not is_utc_aware(collection_timestamp):
        raise ValueError(
            "evaluation_time and collection_timestamp must be timezone-aware UTC"
        )
    return evaluation_time, collection_timestamp


def _require_explicit_oi_utc_times(evaluation_time, collection_timestamp):
    from apps.market_data.oi_contract import is_utc_aware

    if evaluation_time is None or collection_timestamp is None:
        raise ValueError(
            "explicit UTC evaluation_time and collection_timestamp are required "
            "for the OI contract route"
        )
    if not is_utc_aware(evaluation_time) or not is_utc_aware(collection_timestamp):
        raise ValueError(
            "evaluation_time and collection_timestamp must be timezone-aware UTC"
        )
    return evaluation_time, collection_timestamp


def _contract_timestamps(evaluation_time, collection_timestamp):
    eval_time = evaluation_time if evaluation_time is not None else django_timezone.now()
    coll_time = collection_timestamp if collection_timestamp is not None else django_timezone.now()
    return eval_time, coll_time


def _read_error_code(exc: Exception) -> str:
    name = type(exc).__name__.lower()
    if isinstance(exc, (TimeoutError, requests.Timeout)) or "timeout" in name:
        return "READ_TIMEOUT"
    if isinstance(exc, (ValueError, TypeError, KeyError, ArithmeticError)) or "parse" in name or "decode" in name:
        return "READ_PARSE_ERROR"
    if isinstance(exc, requests.RequestException) or "connection" in name:
        return "SOURCE_UNAVAILABLE"
    return "READ_ERROR"


@dataclass(frozen=True)
class _ReadAttempt:
    value: object = None
    reason_code: str | None = None
    detail: str | None = None


def _pair_exchange_id(pair):
    try:
        exchange = pair.exchange
        if exchange is None or getattr(exchange, "pk", None) is None:
            return None
        return getattr(exchange, "exchange_id", None)
    except Exception:
        return None

TIMEFRAME_SECONDS = {
    '5m': 5 * 60,
    '15m': 15 * 60,
    '1h': 60 * 60,
    '4h': 4 * 60 * 60,
    '12h': 12 * 60 * 60,
    '1d': 24 * 60 * 60,
}

# Ticker aliases so users can pass SOLANA, CASPER, BTCUSDT, BTC/USDT:USDT, etc.
TICKER_ALIASES = {
    'SOLANA': 'SOL',
    'CASPER': 'CSPR',
    'CARDANO': 'ADA',
    'MONERO': 'XMR',
    'LITECOIN': 'LTC',
    'HEDERA': 'HBAR',
    'STELLAR': 'XLM',
    'RIPPLE': 'XRP',
    'KASPA': 'KAS',
    'ALGORAND': 'ALGO',
    'QUANT': 'QNT',
    'VECHAIN': 'VET',
    'BITCOIN': 'BTC',
    'ETHEREUM': 'ETH',
}

COIN_PRESETS: dict[str, list[str]] = {
    'user_core': ['BTC', 'ETH', 'XRP', 'XLM', 'XMR', 'LTC', 'HBAR', 'KAS', 'SOL', 'CSPR', 'ADA'],
    'iso20022': ['XRP', 'XLM', 'HBAR', 'ALGO', 'QNT', 'IOTA', 'ADA', 'XDC', 'VET', 'CSPR'],
    'liquid_squeeze': ['BNB', 'LINK', 'DOGE', 'AVAX', 'SUI', 'TON', 'AAVE', 'BCH', 'DOT'],
    'all_core': [
        'BTC', 'ETH', 'SOL', 'XRP', 'XLM', 'ADA', 'LTC', 'XMR',
        'HBAR', 'KAS', 'CSPR', 'ALGO', 'QNT', 'IOTA', 'XDC', 'VET',
        'BNB', 'LINK', 'DOGE', 'AVAX', 'SUI', 'TON', 'AAVE', 'BCH', 'DOT',
    ],
}


def normalize_base_asset(raw: str) -> str:
    """Normalize 'SOLANA', 'BTC/USDT:USDT', 'ETHUSDT' -> 'SOL', 'BTC', 'ETH'."""
    token = str(raw or '').strip().upper()
    if '/' in token:
        token = token.split('/', 1)[0]
    if token.endswith('USDT') and len(token) > 4:
        token = token[:-4]
    elif token.endswith('USD') and len(token) > 3:
        token = token[:-3]
    return TICKER_ALIASES.get(token, token)


def to_perp_symbol(base: str) -> str:
    return f"{normalize_base_asset(base)}/USDT:USDT"


def to_binance_symbol(base: str) -> str:
    return f"{normalize_base_asset(base)}USDT"


def _parse_decimal(value) -> Decimal | None:
    if value in (None, ''):
        return None
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError, TypeError):
        return None


def _parse_contract_timestamp(raw) -> tuple[datetime | None, str | None]:
    """Strict contract parser: never normalizes naive or non-UTC timestamps."""
    if raw is None:
        return None, "missing timestamp"
    if isinstance(raw, datetime):
        if raw.tzinfo is None or raw.utcoffset() is None:
            return None, f"naive timestamp rejected: {raw.isoformat()}"
        if raw.utcoffset() != timedelta(0):
            return None, f"non-UTC timestamp rejected: {raw.isoformat()}"
        return raw, None
    text = str(raw).strip()
    if not text:
        return None, "missing timestamp"
    try:
        num = float(text)
        if num > 1e14:
            num /= 1_000_000.0
        elif num > 1e11:
            num /= 1_000.0
        if num <= 0:
            return None, f"invalid timestamp: {text}"
        return datetime.fromtimestamp(num, tz=dt_timezone.utc), None
    except ValueError:
        pass
    clean = text.replace('Z', '+00:00')
    try:
        dt = datetime.fromisoformat(clean)
    except ValueError:
        dt = None
    if dt is not None:
        if dt.tzinfo is None or dt.utcoffset() is None:
            return None, f"naive timestamp rejected: {text}"
        if dt.utcoffset() != timedelta(0):
            return None, f"non-UTC timestamp rejected: {text}"
        return dt, None
    return None, f"invalid timestamp: {text}"


def parse_timestamp_utc(raw) -> datetime | None:
    """Parse Unix s/ms/us or ISO datetime string into timezone-aware UTC datetime."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None

    # Numeric epoch (seconds, milliseconds, or microseconds)
    try:
        num = float(text)
        if num > 1e14:          # microseconds (Binance 2025+ spot format)
            num /= 1_000_000.0
        elif num > 1e11:        # milliseconds
            num /= 1_000.0
        if num <= 0:
            return None
        return datetime.fromtimestamp(num, tz=dt_timezone.utc)
    except ValueError:
        pass

    # ISO-like formats: "2024-01-01 00:05:00", "2024-01-01T00:05:00Z"
    clean = text.replace('Z', '+00:00')
    try:
        dt = datetime.fromisoformat(clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=dt_timezone.utc)
        return dt.astimezone(dt_timezone.utc)
    except ValueError:
        pass

    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d %H:%M', '%Y-%m-%d', '%Y/%m/%d %H:%M:%S'):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=dt_timezone.utc)
        except ValueError:
            continue
    return None


def iter_months(start_ym: str, end_ym: str) -> list[tuple[int, int]]:
    """Return inclusive list of (year, month) tuples between 'YYYY-MM' bounds."""
    sy, sm = (int(x) for x in start_ym.split('-'))
    ey, em = (int(x) for x in end_ym.split('-'))
    months: list[tuple[int, int]] = []
    y, m = sy, sm
    while (y, m) <= (ey, em):
        months.append((y, m))
        m += 1
        if m > 12:
            m = 1
            y += 1
    return months


def iter_days(start_date: date, end_date: date) -> list[date]:
    days: list[date] = []
    cur = start_date
    while cur <= end_date:
        days.append(cur)
        cur += timedelta(days=1)
    return days


def resample_ohlcv(
    rows: list[tuple[datetime, Decimal, Decimal, Decimal, Decimal, Decimal]],
    timeframe: str,
) -> list[tuple[datetime, Decimal, Decimal, Decimal, Decimal, Decimal]]:
    """Aggregate arbitrary OHLCV rows into exact UTC timeframe buckets without pandas."""
    bucket_sec = TIMEFRAME_SECONDS.get(timeframe)
    if not bucket_sec:
        raise ValueError(f"Неподдерживаемый таймфрейм: {timeframe}")

    buckets: dict[datetime, list] = {}
    for ts, o, h, l, c, v in sorted(rows, key=lambda r: r[0]):
        epoch = int(ts.timestamp())
        aligned = datetime.fromtimestamp(epoch - (epoch % bucket_sec), tz=dt_timezone.utc)
        existing = buckets.get(aligned)
        if existing is None:
            buckets[aligned] = [aligned, o, h, l, c, v]
        else:
            if h > existing[2]:
                existing[2] = h
            if l < existing[3]:
                existing[3] = l
            existing[4] = c
            existing[5] += v
    return [tuple(buckets[k]) for k in sorted(buckets)]


def _extract_csv_rows_from_zip(raw_bytes: bytes) -> list[list[str]]:
    rows: list[list[str]] = []
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        for name in zf.namelist():
            if not name.lower().endswith('.csv'):
                continue
            with zf.open(name) as fh:
                reader = csv.reader(io.TextIOWrapper(fh, encoding='utf-8', errors='replace'))
                for row in reader:
                    if row:
                        rows.append(row)
    return rows


def parse_binance_klines_rows(rows: list[list[str]]) -> list[tuple[datetime, Decimal, Decimal, Decimal, Decimal, Decimal]]:
    """Parse Binance Vision klines CSV rows (both headerless and headered)."""
    out = []
    for row in rows:
        if len(row) < 6:
            continue
        if row[0].strip().lower() in ('open_time', 'timestamp', 'time'):
            continue
        ts = parse_timestamp_utc(row[0])
        o = _parse_decimal(row[1])
        h = _parse_decimal(row[2])
        l = _parse_decimal(row[3])
        c = _parse_decimal(row[4])
        v = _parse_decimal(row[5])
        if None in (ts, o, h, l, c, v):
            continue
        out.append((ts, o, h, l, c, v))
    return out


def _parse_contract_klines_rows(rows: list[list[str]]):
    """Strict contract-mode klines parser: no implicit zero, no naive timestamps."""
    out = []
    errors = []
    for row in rows:
        if len(row) < 6:
            errors.append("short kline row")
            continue
        if row[0].strip().lower() in ('open_time', 'timestamp', 'time'):
            continue
        ts, ts_err = _parse_contract_timestamp(row[0])
        if ts_err:
            errors.append(ts_err)
            continue
        o, h, l, c, v = (_parse_decimal(row[i]) for i in range(1, 6))
        if None in (o, h, l, c, v):
            errors.append(f"missing/invalid OHLCV value at {row[0]}")
            continue
        out.append((ts, o, h, l, c, v))
    return out, errors


def parse_binance_funding_rows(rows: list[list[str]]) -> list[tuple[datetime, Decimal, int]]:
    """Parse Binance Vision fundingRate CSV rows."""
    out = []
    for row in rows:
        if len(row) < 3:
            continue
        if row[0].strip().lower() in ('calc_time', 'timestamp', 'funding_time'):
            continue
        ts = parse_timestamp_utc(row[0])
        try:
            interval_h = int(float(row[1])) if row[1].strip() else 8
        except ValueError:
            interval_h = 8
        rate = _parse_decimal(row[2])
        if ts is None or rate is None:
            continue
        out.append((ts, rate, max(1, interval_h)))
    return out


def _parse_binance_funding_interval_contract(raw) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, str):
        text = raw.strip()
        if not text.isdigit():
            return None
        value = int(text)
    else:
        return None
    return value if 1 <= value <= 24 else None


def _parse_binance_funding_rows_contract(rows: list[list[str]]):
    """Strict F4-2 funding parser: explicit interval 1..24, no default 8."""
    out = []
    errors = []
    for row in rows:
        if len(row) < 3:
            errors.append("short funding row")
            continue
        raw_ts = str(row[0])
        if raw_ts.strip().lower() in ('calc_time', 'timestamp', 'funding_time'):
            continue
        ts, ts_err = _parse_contract_timestamp(raw_ts)
        if ts_err:
            errors.append(ts_err)
            continue
        interval_h = _parse_binance_funding_interval_contract(row[1])
        if interval_h is None:
            errors.append(f"invalid/missing funding interval at {raw_ts}")
            continue
        rate = _parse_decimal(row[2])
        if rate is None:
            errors.append(f"missing/invalid funding rate at {raw_ts}")
            continue
        out.append((ts, rate, interval_h))
    return out, errors


def parse_binance_metrics_rows(rows: list[list[str]]) -> list[tuple[datetime, Decimal, Decimal | None]]:
    """Parse Binance Vision futures metrics CSV and downsample 5m OI snapshots to hourly."""
    hourly: dict[datetime, tuple[datetime, Decimal, Decimal | None]] = {}
    for row in rows:
        if len(row) < 4:
            continue
        if row[0].strip().lower() in ('create_time', 'timestamp'):
            continue
        ts = parse_timestamp_utc(row[0])
        oi = _parse_decimal(row[2])
        oi_usd = _parse_decimal(row[3])
        if ts is None or oi is None:
            continue
        hour_key = ts.replace(minute=0, second=0, microsecond=0)
        # Keep the last snapshot inside each hour (closest to hour close, no lookahead)
        prev = hourly.get(hour_key)
        if prev is None or ts >= prev[0]:
            hourly[hour_key] = (ts, oi, oi_usd)
    return [(hour_key, val[1], val[2]) for hour_key, val in sorted(hourly.items())]


def _parse_binance_metrics_rows_contract(rows: list[list[str]]):
    """Strict F5-2 OI metrics parser: explicit UTC timestamps, no implicit zero."""
    hourly: dict[datetime, tuple[datetime, Decimal, Decimal | None]] = {}
    errors: list[str] = []
    for row in rows:
        if len(row) < 4:
            errors.append("short metrics row")
            continue
        raw_ts = str(row[0])
        if raw_ts.strip().lower() in ('create_time', 'timestamp'):
            continue
        ts, ts_err = _parse_contract_timestamp(raw_ts)
        if ts_err:
            errors.append(ts_err)
            continue
        oi = _parse_decimal(row[2])
        if oi is None or not oi.is_finite() or oi < 0:
            errors.append(f"missing/invalid OI at {raw_ts}")
            continue
        raw_usd = str(row[3]) if row[3] is not None else ''
        if raw_usd.strip() == '':
            oi_usd = None
        else:
            oi_usd = _parse_decimal(raw_usd)
            if oi_usd is None or not oi_usd.is_finite() or oi_usd < 0:
                errors.append(f"invalid OI USD at {raw_ts}")
                continue
        hour_key = ts.replace(minute=0, second=0, microsecond=0)
        prev = hourly.get(hour_key)
        if prev is None or ts >= prev[0]:
            hourly[hour_key] = (ts, oi, oi_usd)
    return [(hour_key, val[1], val[2]) for hour_key, val in sorted(hourly.items())], errors


class HistoricalDataImporter:
    """Downloads and imports historical crypto market data into Nautilus DB."""

    def __init__(self, timeout: int = 20, max_workers: int = 6):
        self.timeout = timeout
        self.max_workers = max(1, int(max_workers))
        self.session = requests.Session()
        self.session.headers.update({'User-Agent': 'Nautilus-CryptoCombine/0.3'})
        self._last_yahoo_read = None
        self._last_coinmetrics_read = None

    def _contract_pair(self, account, base_asset):
        if account is None:
            return None
        if getattr(account, "pk", None) is None:
            return None
        state = getattr(account, "_state", None)
        if state is not None and getattr(state, "adding", False):
            return None
        if not getattr(account, "exchange_id", None):
            return None
        try:
            pair = self.ensure_pair(account, base_asset)
        except Exception as exc:
            logger.warning("Contract importer pair resolution failed: %s", exc)
            return None
        try:
            from apps.market_data import candle_writer
            exchange, reason = candle_writer._validate_pair_identity(pair)
        except Exception:
            return None
        if exchange is None or reason is not None:
            return None
        return pair

    @staticmethod
    def _write_row_contract(pair, timeframe, row, *, evaluation_time, collection_timestamp):
        from apps.market_data import candle_writer

        ts, o, h, l, c, v = row
        return candle_writer.write_candle(
            pair=pair,
            timeframe=timeframe,
            event_timestamp=ts,
            collection_timestamp=collection_timestamp,
            open=o,
            high=h,
            low=l,
            close=c,
            volume=v,
            source_exchange=_pair_exchange_id(pair),
            schema_ingestion_version=SCHEMA_INGESTION_VERSION,
            evaluation_time=evaluation_time,
        )

    def _process_contract_rows(self, pair, timeframe, rows, *, evaluation_time, collection_timestamp):
        accepted = rejected = duplicates = errors = 0
        for row in rows:
            try:
                outcome = self._write_row_contract(
                    pair, timeframe, row,
                    evaluation_time=evaluation_time,
                    collection_timestamp=collection_timestamp,
                )
            except Exception as exc:
                errors += 1
                logger.warning("Contract importer write failed for %s %s: %s", getattr(pair, "symbol", pair), timeframe, exc)
                continue
            if outcome.accepted:
                accepted += 1
            elif outcome.rejected:
                rejected += 1
                if outcome.reason == "DUPLICATE_CANDLE":
                    duplicates += 1
            else:
                errors += 1
        return accepted, rejected, duplicates, errors

    @staticmethod
    def _record_pair_observation(pair, timeframe, reason_code, collection_timestamp, detail=None):
        from apps.market_data import candle_writer

        try:
            return candle_writer.record_candle_observation(
                pair=pair,
                timeframe=timeframe,
                reason_code=reason_code,
                collection_timestamp=collection_timestamp,
                event_timestamp=None,
                source_exchange=_pair_exchange_id(pair),
                schema_ingestion_version=SCHEMA_INGESTION_VERSION,
                detail=detail,
            )
        except Exception as exc:
            logger.warning("Contract importer observation failed for %s %s: %s", getattr(pair, "symbol", pair), timeframe, exc)
            return None

    def _download_zip_attempt(self, url: str) -> _ReadAttempt:
        try:
            resp = self.session.get(url, timeout=self.timeout)
            if resp.status_code == 404:
                return _ReadAttempt(value=None, reason_code="NO_DATA", detail=f"404 {url}")
            resp.raise_for_status()
            content = resp.content
            if not content:
                return _ReadAttempt(value=None, reason_code="NO_DATA", detail=f"empty response {url}")
            return _ReadAttempt(value=content)
        except requests.Timeout as exc:
            logger.debug("Download timeout %s: %s", url, exc)
            return _ReadAttempt(value=None, reason_code="READ_TIMEOUT", detail=f"{url}: {exc}")
        except requests.RequestException as exc:
            logger.debug("Download failed %s: %s", url, exc)
            return _ReadAttempt(value=None, reason_code="SOURCE_UNAVAILABLE", detail=f"{url}: {exc}")
        except Exception as exc:
            logger.debug("Download error %s: %s", url, exc)
            return _ReadAttempt(value=None, reason_code="READ_ERROR", detail=f"{url}: {exc}")

    def _download_zip(self, url: str) -> bytes | None:
        try:
            resp = self.session.get(url, timeout=self.timeout)
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return resp.content
        except requests.RequestException as exc:
            logger.debug("Download failed %s: %s", url, exc)
            return None

    @staticmethod
    def ensure_pair(account: ExchangeAccount, base_asset: str) -> TradingPair:
        base = normalize_base_asset(base_asset)
        symbol = to_perp_symbol(base)
        pair, _ = TradingPair.objects.get_or_create(
            symbol=symbol,
            exchange=account,
            defaults={'base_asset': base, 'quote_asset': 'USDT', 'is_active': True},
        )
        return pair

    def import_binance_vision(
        self,
        account: ExchangeAccount,
        base_asset: str,
        start_ym: str,
        end_ym: str,
        timeframe: str = '1h',
        include_funding: bool = True,
        include_oi: bool = True,
        oi_days: int | None = None,
        *,
        evaluation_time=None,
        collection_timestamp=None,
    ) -> dict:
        """Import klines + settled funding + hourly OI from data.binance.vision."""
        base = normalize_base_asset(base_asset)
        binance_sym = to_binance_symbol(base)
        use_contract = _candle_writer_integration_enabled()
        use_funding_contract = include_funding and _funding_writer_integration_enabled()
        use_oi_contract = include_oi and _oi_writer_integration_enabled()
        if use_funding_contract:
            _require_explicit_utc_times(evaluation_time, collection_timestamp)
        if use_oi_contract:
            _require_explicit_oi_utc_times(evaluation_time, collection_timestamp)
        if use_contract or use_funding_contract or use_oi_contract:
            evaluation_time, collection_timestamp = _contract_timestamps(evaluation_time, collection_timestamp)
            pair = self._contract_pair(account, base)
        else:
            pair = self.ensure_pair(account, base)
        months = iter_months(start_ym, end_ym)

        stats = {
            'symbol': pair.symbol if pair is not None else to_perp_symbol(base),
            'binance_symbol': binance_sym,
            'candles': 0,
            'funding': 0,
            'oi': 0,
            'kline_files': 0,
            'funding_files': 0,
            'oi_files': 0,
        }
        if use_contract:
            stats.update({'candles_rejected': 0, 'candles_errors': 0, 'candles_missing': 0})
        if use_funding_contract:
            stats.update({
                'funding_rejected': 0,
                'funding_errors': 0,
                'funding_missing': 0,
                'funding_duplicates': 0,
            })
        if use_oi_contract:
            stats.update({
                'oi_rejected': 0,
                'oi_errors': 0,
                'oi_missing': 0,
                'oi_duplicates': 0,
            })
        if (use_contract or use_funding_contract or use_oi_contract) and pair is None:
            return stats

        # 1. Monthly Klines
        kline_urls = [
            f"{BINANCE_VISION_BASE}/monthly/klines/{binance_sym}/{timeframe}/"
            f"{binance_sym}-{timeframe}-{y:04d}-{m:02d}.zip"
            for y, m in months
        ]
        if use_contract:
            with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                futs = [pool.submit(self._download_zip_attempt, u) for u in kline_urls]
                for fut in as_completed(futs):
                    attempt = fut.result()
                    if attempt.value is None:
                        if attempt.reason_code == "NO_DATA":
                            stats['candles_missing'] += 1
                        else:
                            stats['candles_errors'] += 1
                        self._record_pair_observation(
                            pair, timeframe, attempt.reason_code or "SOURCE_UNAVAILABLE",
                            collection_timestamp, detail=attempt.detail,
                        )
                        continue
                    stats['kline_files'] += 1
                    try:
                        parsed, invalid_rows = _parse_contract_klines_rows(
                            _extract_csv_rows_from_zip(attempt.value),
                        )
                    except Exception as exc:
                        stats['candles_errors'] += 1
                        self._record_pair_observation(
                            pair, timeframe, "READ_PARSE_ERROR",
                            collection_timestamp, detail=str(exc),
                        )
                        continue
                    if invalid_rows:
                        stats['candles_rejected'] += len(invalid_rows)
                        self._record_pair_observation(
                            pair, timeframe, "READ_VALIDATION_ERROR",
                            collection_timestamp,
                            detail=f"{len(invalid_rows)} invalid row(s): {invalid_rows[0]}",
                        )
                    if not parsed:
                        if not invalid_rows:
                            stats['candles_missing'] += 1
                            self._record_pair_observation(
                                pair, timeframe, "NO_DATA",
                                collection_timestamp, detail="empty kline archive",
                            )
                        continue
                    accepted, rejected, _dups, errors = self._process_contract_rows(
                        pair, timeframe, parsed,
                        evaluation_time=evaluation_time,
                        collection_timestamp=collection_timestamp,
                    )
                    stats['candles'] += accepted
                    stats['candles_rejected'] += rejected
                    stats['candles_errors'] += errors
        else:
            candle_objs: list[Candle] = []
            with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                futs = [pool.submit(self._download_zip, u) for u in kline_urls]
                for fut in as_completed(futs):
                    blob = fut.result()
                    if not blob:
                        continue
                    stats['kline_files'] += 1
                    parsed = parse_binance_klines_rows(_extract_csv_rows_from_zip(blob))
                    for ts, o, h, l, c, v in parsed:
                        candle_objs.append(Candle(
                            pair=pair, timeframe=timeframe, timestamp=ts,
                            open=o, high=h, low=l, close=c, volume=v,
                        ))
            if candle_objs:
                Candle.objects.bulk_create(candle_objs, batch_size=1000, ignore_conflicts=True)
                stats['candles'] = len(candle_objs)

        # 2. Monthly Settled Funding
        if include_funding:
            funding_urls = [
                f"{BINANCE_VISION_BASE}/monthly/fundingRate/{binance_sym}/"
                f"{binance_sym}-fundingRate-{y:04d}-{m:02d}.zip"
                for y, m in months
            ]
            if use_funding_contract:
                from apps.market_data import funding_writer
                from apps.market_data.funding_contract import APPROVED_FUNDING_SCHEMA_VERSION

                exchange_id = _pair_exchange_id(pair)
                if exchange_id != 'binance':
                    stats['funding_errors'] += 1
                    logger.warning(
                        "Contract funding import rejected non-Binance pair exchange %r for %s",
                        exchange_id, getattr(pair, 'symbol', None),
                    )
                else:
                    with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                        futs = [pool.submit(self._download_zip_attempt, u) for u in funding_urls]
                        for fut in as_completed(futs):
                            attempt = fut.result()
                            if attempt.value is None:
                                if attempt.reason_code == "NO_DATA":
                                    stats['funding_missing'] += 1
                                else:
                                    stats['funding_errors'] += 1
                                continue
                            stats['funding_files'] += 1
                            try:
                                parsed, invalid_rows = _parse_binance_funding_rows_contract(
                                    _extract_csv_rows_from_zip(attempt.value),
                                )
                            except Exception as exc:
                                stats['funding_errors'] += 1
                                logger.warning("Contract funding parse failed %s: %s", binance_sym, exc)
                                continue
                            if invalid_rows:
                                stats['funding_rejected'] += len(invalid_rows)
                            for ts, rate, interval_h in parsed:
                                try:
                                    outcome = funding_writer.write_funding_rate(
                                        pair=pair,
                                        event_timestamp=ts,
                                        collection_timestamp=collection_timestamp,
                                        evaluation_time=evaluation_time,
                                        rate=rate,
                                        interval_hours=interval_h,
                                        source_exchange=exchange_id,
                                        schema_ingestion_version=APPROVED_FUNDING_SCHEMA_VERSION,
                                    )
                                except Exception as exc:
                                    stats['funding_errors'] += 1
                                    logger.warning("Contract funding write error %s: %s", binance_sym, exc)
                                    continue
                                if outcome.accepted:
                                    stats['funding'] += 1
                                elif outcome.rejected:
                                    stats['funding_rejected'] += 1
                                    if outcome.reason == funding_writer.REASON_DUPLICATE_FUNDING:
                                        stats['funding_duplicates'] += 1
                                else:
                                    stats['funding_errors'] += 1
            else:
                funding_objs: list[FundingHistory] = []
                with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                    futs = [pool.submit(self._download_zip, u) for u in funding_urls]
                    for fut in as_completed(futs):
                        blob = fut.result()
                        if not blob:
                            continue
                        stats['funding_files'] += 1
                        parsed = parse_binance_funding_rows(_extract_csv_rows_from_zip(blob))
                        for ts, rate, interval_h in parsed:
                            funding_objs.append(FundingHistory(
                                pair=pair, timestamp=ts, rate=rate,
                                interval_hours=interval_h, source='binance_vision',
                            ))
                if funding_objs:
                    FundingHistory.objects.bulk_create(funding_objs, batch_size=1000, ignore_conflicts=True)
                    stats['funding'] = len(funding_objs)

        # 3. Daily Metrics (Open Interest, downsampled to 1h)
        # Only attempt OI if klines existed (avoids wasting hundreds of 404 requests on unlisted coins).
        if include_oi and stats['kline_files'] > 0:
            sy, sm = (int(x) for x in start_ym.split('-'))
            ey, em = (int(x) for x in end_ym.split('-'))
            start_d = date(sy, sm, 1)
            next_m = date(ey + (1 if em == 12 else 0), 1 if em == 12 else em + 1, 1)
            if use_oi_contract:
                end_d = min(next_m - timedelta(days=1), evaluation_time.date() - timedelta(days=1))
            else:
                end_d = min(next_m - timedelta(days=1), datetime.now(tz=dt_timezone.utc).date() - timedelta(days=1))
            if oi_days is not None and oi_days > 0:
                start_d = max(start_d, end_d - timedelta(days=oi_days - 1))
            # Binance Vision futures metrics start around 2021-12-01.
            start_d = max(start_d, date(2021, 12, 1))
            if start_d <= end_d:
                day_urls = [
                    f"{BINANCE_VISION_BASE}/daily/metrics/{binance_sym}/"
                    f"{binance_sym}-metrics-{d.year:04d}-{d.month:02d}-{d.day:02d}.zip"
                    for d in iter_days(start_d, end_d)
                ]
                if use_oi_contract:
                    from apps.market_data import oi_writer
                    from apps.market_data.oi_contract import APPROVED_OI_SCHEMA_VERSION

                    exchange_id = _pair_exchange_id(pair)
                    if exchange_id != 'binance':
                        stats['oi_errors'] += 1
                        logger.warning(
                            "Contract OI import rejected non-Binance pair exchange %r for %s",
                            exchange_id, getattr(pair, 'symbol', None),
                        )
                    else:
                        with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                            futs = [pool.submit(self._download_zip_attempt, u) for u in day_urls]
                            for fut in as_completed(futs):
                                attempt = fut.result()
                                if attempt.value is None:
                                    if attempt.reason_code == "NO_DATA":
                                        stats['oi_missing'] += 1
                                    else:
                                        stats['oi_errors'] += 1
                                    continue
                                stats['oi_files'] += 1
                                try:
                                    parsed, invalid_rows = _parse_binance_metrics_rows_contract(
                                        _extract_csv_rows_from_zip(attempt.value),
                                    )
                                except Exception as exc:
                                    stats['oi_errors'] += 1
                                    logger.warning("Contract OI parse failed %s: %s", binance_sym, exc)
                                    continue
                                if invalid_rows:
                                    stats['oi_rejected'] += len(invalid_rows)
                                for ts, oi, oi_usd in parsed:
                                    try:
                                        outcome = oi_writer.write_oi_history(
                                            pair=pair,
                                            event_timestamp=ts,
                                            collection_timestamp=collection_timestamp,
                                            evaluation_time=evaluation_time,
                                            open_interest=oi,
                                            open_interest_usd=oi_usd,
                                            mark_price=None,
                                            source_exchange=exchange_id,
                                            schema_ingestion_version=APPROVED_OI_SCHEMA_VERSION,
                                        )
                                    except Exception as exc:
                                        stats['oi_errors'] += 1
                                        logger.warning("Contract OI write error %s: %s", binance_sym, exc)
                                        continue
                                    if outcome.accepted:
                                        stats['oi'] += 1
                                    elif outcome.rejected:
                                        stats['oi_rejected'] += 1
                                        if outcome.reason == oi_writer.REASON_DUPLICATE_OI:
                                            stats['oi_duplicates'] += 1
                                    else:
                                        stats['oi_errors'] += 1
                else:
                    oi_objs: list[OpenInterestHistory] = []
                    with ThreadPoolExecutor(max_workers=self.max_workers) as pool:
                        futs = [pool.submit(self._download_zip, u) for u in day_urls]
                        for fut in as_completed(futs):
                            blob = fut.result()
                            if not blob:
                                continue
                            stats['oi_files'] += 1
                            parsed = parse_binance_metrics_rows(_extract_csv_rows_from_zip(blob))
                            for ts, oi, oi_usd in parsed:
                                oi_objs.append(OpenInterestHistory(
                                    pair=pair, timestamp=ts, open_interest=oi,
                                    open_interest_usd=oi_usd, source='binance_vision',
                                ))
                    if oi_objs:
                        OpenInterestHistory.objects.bulk_create(oi_objs, batch_size=1000, ignore_conflicts=True)
                        stats['oi'] = len(oi_objs)

        return stats

    def import_local_csv(
        self,
        account: ExchangeAccount,
        base_asset: str,
        file_path: str | Path,
        timeframe: str = '1h',
        start_dt: datetime | None = None,
        end_dt: datetime | None = None,
        *,
        evaluation_time=None,
        collection_timestamp=None,
    ) -> dict:
        """Import OHLCV from a local CSV or ZIP file (e.g. btc-cycle-data / CryptoDataDownload)."""
        path = Path(file_path)
        if not path.exists():
            raise FileNotFoundError(f"Файл не найден: {path}")

        use_contract = _candle_writer_integration_enabled()
        if use_contract:
            evaluation_time, collection_timestamp = _contract_timestamps(evaluation_time, collection_timestamp)
            pair = self._contract_pair(account, base_asset)
            if pair is None:
                return {
                    'symbol': to_perp_symbol(base_asset), 'raw_rows': 0, 'candles': 0,
                    'candles_rejected': 0, 'candles_errors': 0, 'candles_missing': 0,
                    'timeframe': timeframe,
                }
        else:
            pair = self.ensure_pair(account, base_asset)
        if use_contract:
            try:
                if path.suffix.lower() == '.zip':
                    raw_rows = _extract_csv_rows_from_zip(path.read_bytes())
                else:
                    with path.open('r', encoding='utf-8', errors='replace') as fh:
                        raw_rows = [r for r in csv.reader(fh) if r]
            except Exception as exc:
                self._record_pair_observation(
                    pair, timeframe, "READ_PARSE_ERROR", collection_timestamp, detail=str(exc),
                )
                return {
                    'symbol': pair.symbol, 'raw_rows': 0, 'candles': 0,
                    'candles_rejected': 0, 'candles_errors': 1, 'candles_missing': 0,
                    'timeframe': timeframe,
                }
        elif path.suffix.lower() == '.zip':
            raw_rows = _extract_csv_rows_from_zip(path.read_bytes())
        else:
            with path.open('r', encoding='utf-8', errors='replace') as fh:
                raw_rows = [r for r in csv.reader(fh) if r]

        # Skip optional comment lines (CryptoDataDownload has a URL on line 1)
        header_idx = None
        for idx, row in enumerate(raw_rows[:5]):
            lowered = [c.strip().lower() for c in row]
            if any(k in lowered for k in ('open', 'close')) and any(
                k in lowered for k in ('timestamp', 'open_time', 'date', 'datetime', 'unix', 'time')
            ):
                header_idx = idx
                break

        parsed_rows: list[tuple[datetime, Decimal, Decimal, Decimal, Decimal, Decimal]] = []
        validation_errors: list[str] = []
        if header_idx is not None:
            header = [c.strip().lower() for c in raw_rows[header_idx]]
            if use_contract:
                missing_cols = [c for c in ('open', 'high', 'low', 'close') if c not in header]
                v_col = next(
                    (i for i, c in enumerate(header) if c.startswith('volume') or c == 'vol'),
                    None,
                )
                if missing_cols or v_col is None:
                    missing = missing_cols + (['volume'] if v_col is None else [])
                    message = f"Не найдены обязательные колонки OHLCV в CSV: {missing}"
                    self._record_pair_observation(
                        pair, timeframe, "READ_VALIDATION_ERROR", collection_timestamp, detail=message,
                    )
                    return {
                        'symbol': pair.symbol, 'raw_rows': 0, 'candles': 0,
                        'candles_rejected': 0, 'candles_errors': 1, 'candles_missing': 0,
                        'timeframe': timeframe,
                    }
                ts_col = next(
                    (i for i, c in enumerate(header) if c in ('timestamp', 'open_time', 'unix', 'datetime', 'date', 'time')),
                    0,
                )
                o_col = header.index('open')
                h_col = header.index('high')
                l_col = header.index('low')
                c_col = header.index('close')
                for row in raw_rows[header_idx + 1:]:
                    if len(row) <= max(ts_col, o_col, h_col, l_col, c_col, v_col):
                        validation_errors.append("short CSV row")
                        continue
                    ts, ts_err = _parse_contract_timestamp(row[ts_col])
                    if ts_err:
                        validation_errors.append(ts_err)
                        continue
                    o = _parse_decimal(row[o_col])
                    h = _parse_decimal(row[h_col])
                    l = _parse_decimal(row[l_col])
                    c = _parse_decimal(row[c_col])
                    v = _parse_decimal(row[v_col])
                    if None in (o, h, l, c, v):
                        validation_errors.append(f"missing/invalid OHLCV value at {row[ts_col]}")
                        continue
                    if start_dt and ts < start_dt:
                        continue
                    if end_dt and ts > end_dt:
                        continue
                    parsed_rows.append((ts, o, h, l, c, v))
            else:
                ts_col = next(
                    (i for i, c in enumerate(header) if c in ('timestamp', 'open_time', 'unix', 'datetime', 'date', 'time')),
                    0,
                )
                o_col = header.index('open')
                h_col = header.index('high')
                l_col = header.index('low')
                c_col = header.index('close')
                v_col = next(
                    (i for i, c in enumerate(header) if c.startswith('volume') or c == 'vol'),
                    None,
                )
                data_iter = raw_rows[header_idx + 1:]
                for row in data_iter:
                    if len(row) <= max(ts_col, o_col, h_col, l_col, c_col):
                        continue
                    ts = parse_timestamp_utc(row[ts_col])
                    o = _parse_decimal(row[o_col])
                    h = _parse_decimal(row[h_col])
                    l = _parse_decimal(row[l_col])
                    c = _parse_decimal(row[c_col])
                    v = _parse_decimal(row[v_col]) if (v_col is not None and v_col < len(row)) else Decimal('0')
                    if None in (ts, o, h, l, c) or v is None:
                        continue
                    if start_dt and ts < start_dt:
                        continue
                    if end_dt and ts > end_dt:
                        continue
                    parsed_rows.append((ts, o, h, l, c, v))
        else:
            if use_contract:
                for row in raw_rows:
                    if len(row) < 6:
                        validation_errors.append("short headerless CSV row")
                        continue
                    ts, ts_err = _parse_contract_timestamp(row[0])
                    if ts_err:
                        validation_errors.append(ts_err)
                        continue
                    o = _parse_decimal(row[1])
                    h = _parse_decimal(row[2])
                    l = _parse_decimal(row[3])
                    c = _parse_decimal(row[4])
                    v = _parse_decimal(row[5])
                    if None in (o, h, l, c, v):
                        validation_errors.append(f"missing/invalid OHLCV value at {row[0]}")
                        continue
                    if start_dt and ts < start_dt:
                        continue
                    if end_dt and ts > end_dt:
                        continue
                    parsed_rows.append((ts, o, h, l, c, v))
            else:
                # Headerless Binance-style CSV: ts, open, high, low, close, volume
                for ts, o, h, l, c, v in parse_binance_klines_rows(raw_rows):
                    if start_dt and ts < start_dt:
                        continue
                    if end_dt and ts > end_dt:
                        continue
                    parsed_rows.append((ts, o, h, l, c, v))

        try:
            aggregated = resample_ohlcv(parsed_rows, timeframe)
        except Exception as exc:
            if use_contract:
                self._record_pair_observation(
                    pair, timeframe, "READ_VALIDATION_ERROR", collection_timestamp, detail=str(exc),
                )
                return {
                    'symbol': pair.symbol, 'raw_rows': len(parsed_rows), 'candles': 0,
                    'candles_rejected': 0, 'candles_errors': 1, 'candles_missing': 0,
                    'timeframe': timeframe,
                }
            raise
        if use_contract:
            accepted = rejected = errors = 0
            if aggregated:
                accepted, rejected, _dups, errors = self._process_contract_rows(
                    pair, timeframe, aggregated,
                    evaluation_time=evaluation_time,
                    collection_timestamp=collection_timestamp,
                )
            missing = 0
            if validation_errors:
                rejected += len(validation_errors)
                self._record_pair_observation(
                    pair, timeframe, "READ_VALIDATION_ERROR", collection_timestamp,
                    detail=f"{len(validation_errors)} invalid row(s): {validation_errors[0]}",
                )
            elif not parsed_rows or not aggregated:
                missing = 1
                self._record_pair_observation(
                    pair, timeframe, "NO_DATA", collection_timestamp,
                    detail="no parsed local CSV rows",
                )
            return {
                'symbol': pair.symbol,
                'raw_rows': len(parsed_rows),
                'candles': accepted,
                'candles_rejected': rejected,
                'candles_errors': errors,
                'candles_missing': missing,
                'timeframe': timeframe,
            }
        candle_objs = [
            Candle(
                pair=pair, timeframe=timeframe, timestamp=ts,
                open=o, high=h, low=l, close=c, volume=v,
            )
            for ts, o, h, l, c, v in aggregated
        ]
        if candle_objs:
            Candle.objects.bulk_create(candle_objs, batch_size=1000, ignore_conflicts=True)

        return {
            'symbol': pair.symbol,
            'raw_rows': len(parsed_rows),
            'candles': len(candle_objs),
            'timeframe': timeframe,
        }

    def import_local_parquet(
        self,
        account: ExchangeAccount,
        base_asset: str,
        file_path: str | Path,
        timeframe: str = '1h',
        start_dt: datetime | None = None,
        end_dt: datetime | None = None,
        *,
        evaluation_time=None,
        collection_timestamp=None,
    ) -> dict:
        """Import OHLCV from a local Parquet file (e.g. multi-asset-ohlcv). Requires pyarrow."""
        try:
            import pyarrow.parquet as pq
        except ImportError as exc:
            raise RuntimeError(
                "Для импорта Parquet установите pyarrow: uv add pyarrow"
            ) from exc

        path = Path(file_path)
        if not path.exists():
            raise FileNotFoundError(f"Файл не найден: {path}")

        use_contract = _candle_writer_integration_enabled()
        if use_contract:
            evaluation_time, collection_timestamp = _contract_timestamps(evaluation_time, collection_timestamp)
            pair = self._contract_pair(account, base_asset)
            if pair is None:
                return {
                    'symbol': to_perp_symbol(base_asset), 'raw_rows': 0, 'candles': 0,
                    'candles_rejected': 0, 'candles_errors': 0, 'candles_missing': 0,
                    'timeframe': timeframe,
                }
        else:
            pair = self.ensure_pair(account, base_asset)
        try:
            table = pq.read_table(path)
        except Exception as exc:
            if use_contract:
                self._record_pair_observation(
                    pair, timeframe, "READ_PARSE_ERROR", collection_timestamp, detail=str(exc),
                )
                return {
                    'symbol': pair.symbol, 'raw_rows': 0, 'candles': 0,
                    'candles_rejected': 0, 'candles_errors': 1, 'candles_missing': 0,
                    'timeframe': timeframe,
                }
            raise
        cols = {name.lower(): name for name in table.column_names}
        ts_name = next((cols[k] for k in ('timestamp', 'open_time', 'datetime', 'date', 'time') if k in cols), None)
        if not ts_name or not all(k in cols for k in ('open', 'high', 'low', 'close')):
            message = f"Не найдены обязательные колонки OHLCV в {path.name}: {table.column_names}"
            if use_contract:
                self._record_pair_observation(
                    pair, timeframe, "READ_VALIDATION_ERROR", collection_timestamp, detail=message,
                )
                return {
                    'symbol': pair.symbol, 'raw_rows': 0, 'candles': 0,
                    'candles_rejected': 0, 'candles_errors': 1, 'candles_missing': 0,
                    'timeframe': timeframe,
                }
            raise ValueError(message)

        ts_vals = table[ts_name].to_pylist()
        o_vals = table[cols['open']].to_pylist()
        h_vals = table[cols['high']].to_pylist()
        l_vals = table[cols['low']].to_pylist()
        c_vals = table[cols['close']].to_pylist()
        v_key = next((k for k in cols if k.startswith('volume') or k == 'vol'), None)
        if use_contract and v_key is None:
            message = f"Не найдена колонка volume в Parquet: {table.column_names}"
            self._record_pair_observation(
                pair, timeframe, "READ_VALIDATION_ERROR", collection_timestamp, detail=message,
            )
            return {
                'symbol': pair.symbol, 'raw_rows': 0, 'candles': 0,
                'candles_rejected': 0, 'candles_errors': 1, 'candles_missing': 0,
                'timeframe': timeframe,
            }
        v_vals = table[cols[v_key]].to_pylist() if v_key else [0] * len(ts_vals)

        parsed_rows = []
        validation_errors = []
        for raw_ts, ro, rh, rl, rc, rv in zip(ts_vals, o_vals, h_vals, l_vals, c_vals, v_vals):
            if use_contract:
                ts, ts_err = _parse_contract_timestamp(raw_ts)
                if ts_err:
                    validation_errors.append(ts_err)
                    continue
            else:
                ts = raw_ts if isinstance(raw_ts, datetime) else parse_timestamp_utc(raw_ts)
                if ts is None:
                    continue
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=dt_timezone.utc)
            o, h, l, c, v = (_parse_decimal(x) for x in (ro, rh, rl, rc, rv))
            if None in (o, h, l, c) or v is None:
                if use_contract:
                    validation_errors.append(f"missing/invalid OHLCV value at {raw_ts}")
                continue
            if start_dt and ts < start_dt:
                continue
            if end_dt and ts > end_dt:
                continue
            parsed_rows.append((ts, o, h, l, c, v))

        try:
            aggregated = resample_ohlcv(parsed_rows, timeframe)
        except Exception as exc:
            if use_contract:
                self._record_pair_observation(
                    pair, timeframe, "READ_VALIDATION_ERROR", collection_timestamp, detail=str(exc),
                )
                return {
                    'symbol': pair.symbol, 'raw_rows': len(parsed_rows), 'candles': 0,
                    'candles_rejected': 0, 'candles_errors': 1, 'candles_missing': 0,
                    'timeframe': timeframe,
                }
            raise
        if use_contract:
            accepted = rejected = errors = 0
            if aggregated:
                accepted, rejected, _dups, errors = self._process_contract_rows(
                    pair, timeframe, aggregated,
                    evaluation_time=evaluation_time,
                    collection_timestamp=collection_timestamp,
                )
            missing = 0
            if validation_errors:
                rejected += len(validation_errors)
                self._record_pair_observation(
                    pair, timeframe, "READ_VALIDATION_ERROR", collection_timestamp,
                    detail=f"{len(validation_errors)} invalid row(s): {validation_errors[0]}",
                )
            elif not parsed_rows or not aggregated:
                missing = 1
                self._record_pair_observation(
                    pair, timeframe, "NO_DATA", collection_timestamp,
                    detail="no parsed local Parquet rows",
                )
            return {
                'symbol': pair.symbol,
                'raw_rows': len(parsed_rows),
                'candles': accepted,
                'candles_rejected': rejected,
                'candles_errors': errors,
                'candles_missing': missing,
                'timeframe': timeframe,
            }
        candle_objs = [
            Candle(
                pair=pair, timeframe=timeframe, timestamp=ts,
                open=o, high=h, low=l, close=c, volume=v,
            )
            for ts, o, h, l, c, v in aggregated
        ]
        if candle_objs:
            Candle.objects.bulk_create(candle_objs, batch_size=1000, ignore_conflicts=True)

        return {
            'symbol': pair.symbol,
            'raw_rows': len(parsed_rows),
            'candles': len(candle_objs),
            'timeframe': timeframe,
        }

    @staticmethod
    def _yahoo_ticker_candidates(base_asset: str) -> list[str]:
        base = normalize_base_asset(base_asset)
        candidates = [f"{base}-USD"]
        if base.startswith('1000') and len(base) > 4:
            candidates.append(f"{base[4:]}-USD")
        if base == 'POL':
            candidates.append('MATIC-USD')
        return candidates

    def _fetch_yahoo_daily(
        self,
        base_asset: str,
        start_date: date,
        end_date: date,
    ) -> dict[date, tuple[Decimal, Decimal, Decimal, Decimal, Decimal]]:
        period1 = int(datetime(start_date.year, start_date.month, start_date.day, tzinfo=dt_timezone.utc).timestamp())
        period2 = int(datetime(end_date.year, end_date.month, end_date.day, 23, 59, 59, tzinfo=dt_timezone.utc).timestamp())
        headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36'}
        last_reason = None
        last_detail = None

        for ticker in self._yahoo_ticker_candidates(base_asset):
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}"
            try:
                resp = self.session.get(
                    url,
                    params={'period1': period1, 'period2': period2, 'interval': '1d'},
                    headers=headers,
                    timeout=self.timeout,
                )
                if resp.status_code == 404:
                    last_reason, last_detail = "NO_DATA", f"404 {ticker}"
                    continue
                resp.raise_for_status()
                payload = resp.json()
            except (requests.RequestException, ValueError) as exc:
                logger.debug("Yahoo fetch failed for %s: %s", ticker, exc)
                last_reason, last_detail = _read_error_code(exc), f"{ticker}: {exc}"
                continue

            results = (payload.get('chart') or {}).get('result') or []
            if not results:
                last_reason, last_detail = "NO_DATA", f"empty Yahoo payload for {ticker}"
                continue
            r0 = results[0] or {}
            timestamps = r0.get('timestamp') or []
            quote = ((r0.get('indicators') or {}).get('quote') or [{}])[0] or {}
            opens = quote.get('open') or []
            highs = quote.get('high') or []
            lows = quote.get('low') or []
            closes = quote.get('close') or []
            volumes = quote.get('volume') or []

            out: dict[date, tuple[Decimal, Decimal, Decimal, Decimal, Decimal]] = {}
            for idx, ts_val in enumerate(timestamps):
                if ts_val is None or idx >= len(closes):
                    continue
                c_dec = _parse_decimal(str(closes[idx])) if closes[idx] is not None else None
                if c_dec is None or c_dec <= 0:
                    continue
                d = datetime.fromtimestamp(int(ts_val), tz=dt_timezone.utc).date()
                if d < start_date or d > end_date:
                    continue
                o_dec = _parse_decimal(str(opens[idx])) if idx < len(opens) and opens[idx] is not None else None
                h_dec = _parse_decimal(str(highs[idx])) if idx < len(highs) and highs[idx] is not None else None
                l_dec = _parse_decimal(str(lows[idx])) if idx < len(lows) and lows[idx] is not None else None
                v_dec = _parse_decimal(str(volumes[idx])) if idx < len(volumes) and volumes[idx] is not None else None
                if _candle_writer_integration_enabled():
                    volume = v_dec if v_dec is not None and v_dec >= 0 else None
                else:
                    volume = v_dec if v_dec and v_dec >= 0 else Decimal('0')
                out[d] = (
                    o_dec if o_dec and o_dec > 0 else c_dec,
                    h_dec if h_dec and h_dec > 0 else c_dec,
                    l_dec if l_dec and l_dec > 0 else c_dec,
                    c_dec,
                    volume,
                )
            if out:
                self._last_yahoo_read = None
                return out
        self._last_yahoo_read = (
            last_reason or "NO_DATA",
            last_detail or f"no Yahoo daily rows for {base_asset}",
        )
        return {}

    def _fetch_coinmetrics_daily(
        self,
        base_asset: str,
        start_date: date,
        end_date: date,
    ) -> dict[date, tuple[Decimal, Decimal, Decimal, Decimal, Decimal]]:
        base = normalize_base_asset(base_asset)
        if base.startswith('1000') and len(base) > 4:
            base = base[4:]
        url = f"https://raw.githubusercontent.com/coinmetrics/data/master/csv/{base.lower()}.csv"
        use_contract = _candle_writer_integration_enabled()
        if use_contract:
            try:
                resp = self.session.get(url, timeout=self.timeout)
                if resp.status_code == 404:
                    self._last_coinmetrics_read = ("NO_DATA", f"404 {url}")
                    return {}
                resp.raise_for_status()
            except requests.RequestException as exc:
                logger.debug("CoinMetrics fetch failed for %s: %s", base, exc)
                self._last_coinmetrics_read = (_read_error_code(exc), f"{url}: {exc}")
                return {}
            out: dict[date, tuple[Decimal, Decimal, Decimal, Decimal, Decimal]] = {}
            try:
                reader = csv.DictReader(io.StringIO(resp.text))
                for row in reader:
                    raw_day = (row.get('time') or '').strip()
                    raw_price = (row.get('PriceUSD') or '').strip()
                    if not raw_day or not raw_price:
                        continue
                    try:
                        d = date.fromisoformat(raw_day[:10])
                    except ValueError:
                        continue
                    if d < start_date or d > end_date:
                        continue
                    price = _parse_decimal(raw_price)
                    if price is None or price <= 0:
                        continue
                    out[d] = (price, price, price, price, Decimal('0'))
            except Exception as exc:
                self._last_coinmetrics_read = ("READ_PARSE_ERROR", str(exc))
                return {}
            if out:
                self._last_coinmetrics_read = None
            else:
                self._last_coinmetrics_read = ("NO_DATA", f"no CoinMetrics rows for {base_asset}")
            return out
        try:
            resp = self.session.get(url, timeout=self.timeout)
            if resp.status_code == 404:
                return {}
            resp.raise_for_status()
        except requests.RequestException as exc:
            logger.debug("CoinMetrics fetch failed for %s: %s", base, exc)
            return {}

        out: dict[date, tuple[Decimal, Decimal, Decimal, Decimal, Decimal]] = {}
        reader = csv.DictReader(io.StringIO(resp.text))
        for row in reader:
            raw_day = (row.get('time') or '').strip()
            raw_price = (row.get('PriceUSD') or '').strip()
            if not raw_day or not raw_price:
                continue
            try:
                d = date.fromisoformat(raw_day[:10])
            except ValueError:
                continue
            if d < start_date or d > end_date:
                continue
            price = _parse_decimal(raw_price)
            if price is None or price <= 0:
                continue
            out[d] = (price, price, price, price, Decimal('0'))
        return out

    def import_deep_daily_history(
        self,
        account: ExchangeAccount,
        base_asset: str,
        start_date: date = date(2012, 1, 1),
        end_date: date | None = None,
        *,
        evaluation_time=None,
        collection_timestamp=None,
    ) -> dict:
        """
        Backfill pre-exchange deep daily (1d) candles from Yahoo Finance (OHLCV)
        and CoinMetrics Community CSV (PriceUSD fallback for earliest years).

        Never overwrites existing 1d candles already in DB (e.g. Binance Futures 2022+).
        """
        end_d = end_date or datetime.now(tz=dt_timezone.utc).date()
        use_contract = _candle_writer_integration_enabled()
        if use_contract:
            evaluation_time, collection_timestamp = _contract_timestamps(evaluation_time, collection_timestamp)
            pair = self._contract_pair(account, base_asset)
            if pair is None:
                return {
                    'symbol': to_perp_symbol(base_asset), 'pair_id': None,
                    'yahoo_rows': 0, 'coinmetrics_rows': 0, 'inserted': 0,
                    'skipped_existing': 0, 'candles_rejected': 0, 'candles_errors': 0,
                    'candles_missing': 0,
                    'min_date': None, 'max_date': None,
                }
            self._last_yahoo_read = None
            self._last_coinmetrics_read = None
            yahoo_rows = self._fetch_yahoo_daily(pair.base_asset, start_date, end_d)
            yahoo_read = self._last_yahoo_read
            cm_rows = self._fetch_coinmetrics_daily(pair.base_asset, start_date, end_d)
            cm_read = self._last_coinmetrics_read
            missing = errors = 0
            for read_state in (yahoo_read, cm_read):
                if not read_state:
                    continue
                if read_state[0] == "NO_DATA":
                    missing += 1
                else:
                    errors += 1
                self._record_pair_observation(
                    pair, '1d', read_state[0], collection_timestamp, detail=read_state[1],
                )
            valid_yahoo: dict[date, tuple[Decimal, Decimal, Decimal, Decimal, Decimal]] = {}
            yahoo_invalid_dates = set()
            for d, row in yahoo_rows.items():
                if row[4] is None:
                    yahoo_invalid_dates.add(d)
                else:
                    valid_yahoo[d] = row
            cm_only_missing = [
                d for d in cm_rows if d not in valid_yahoo and d not in yahoo_invalid_dates
            ]
            validation_invalid = len(yahoo_invalid_dates) + len(cm_only_missing)
            if validation_invalid:
                self._record_pair_observation(
                    pair, '1d', "READ_VALIDATION_ERROR", collection_timestamp,
                    detail=(
                        f"{validation_invalid} day(s) missing valid volume "
                        "(Yahoo/CoinMetrics)"
                    ),
                )
            if not valid_yahoo and not yahoo_read and not cm_read and validation_invalid == 0:
                missing += 1
                self._record_pair_observation(
                    pair, '1d', "NO_DATA", collection_timestamp, detail="no deep daily rows",
                )
            inserted = rejected = duplicates = row_errors = 0
            rejected += validation_invalid
            for d in sorted(valid_yahoo.keys()):
                o, h, l, c, v = valid_yahoo[d]
                ts = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=dt_timezone.utc)
                accepted, row_rejected, row_dups, errs = self._process_contract_rows(
                    pair, '1d', [(ts, o, h, l, c, v)],
                    evaluation_time=evaluation_time,
                    collection_timestamp=collection_timestamp,
                )
                inserted += accepted
                rejected += row_rejected
                duplicates += row_dups
                row_errors += errs
            errors += row_errors
            all_dates = sorted(set(valid_yahoo) | set(cm_rows) | yahoo_invalid_dates)
            return {
                'symbol': pair.symbol,
                'pair_id': pair.id,
                'yahoo_rows': len(yahoo_rows),
                'coinmetrics_rows': len(cm_rows),
                'inserted': inserted,
                'skipped_existing': duplicates,
                'candles_rejected': rejected,
                'candles_errors': errors,
                'candles_missing': missing,
                'min_date': all_dates[0].isoformat() if all_dates else None,
                'max_date': all_dates[-1].isoformat() if all_dates else None,
            }
        pair = self.ensure_pair(account, base_asset)

        yahoo_rows = self._fetch_yahoo_daily(pair.base_asset, start_date, end_d)
        cm_rows = self._fetch_coinmetrics_daily(pair.base_asset, start_date, end_d)

        # Merge Yahoo OHLCV with CoinMetrics close-only fallback for earlier missing days
        merged: dict[date, tuple[Decimal, Decimal, Decimal, Decimal, Decimal]] = dict(cm_rows)
        merged.update(yahoo_rows)

        existing_dates = {
            (ts.astimezone(dt_timezone.utc).date() if ts.tzinfo else ts.date())
            for ts in Candle.objects.filter(pair=pair, timeframe='1d').values_list('timestamp', flat=True)
        }

        candle_objs: list[Candle] = []
        skipped_existing = 0
        for d in sorted(merged.keys()):
            if d in existing_dates:
                skipped_existing += 1
                continue
            o, h, l, c, v = merged[d]
            candle_objs.append(
                Candle(
                    pair=pair,
                    timeframe='1d',
                    timestamp=datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=dt_timezone.utc),
                    open=o,
                    high=h,
                    low=l,
                    close=c,
                    volume=v,
                )
            )

        if candle_objs:
            Candle.objects.bulk_create(candle_objs, batch_size=1000, ignore_conflicts=True)

        all_dates = sorted(merged.keys())
        return {
            'symbol': pair.symbol,
            'pair_id': pair.id,
            'yahoo_rows': len(yahoo_rows),
            'coinmetrics_rows': len(cm_rows),
            'inserted': len(candle_objs),
            'skipped_existing': skipped_existing,
            'min_date': all_dates[0].isoformat() if all_dates else None,
            'max_date': all_dates[-1].isoformat() if all_dates else None,
        }

