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
from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

import requests

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import Candle, FundingHistory, OpenInterestHistory

logger = logging.getLogger(__name__)

BINANCE_VISION_BASE = 'https://data.binance.vision/data/futures/um'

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


class HistoricalDataImporter:
    """Downloads and imports historical crypto market data into Nautilus DB."""

    def __init__(self, timeout: int = 20, max_workers: int = 6):
        self.timeout = timeout
        self.max_workers = max(1, int(max_workers))
        self.session = requests.Session()
        self.session.headers.update({'User-Agent': 'Nautilus-CryptoCombine/0.3'})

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
    ) -> dict:
        """Import klines + settled funding + hourly OI from data.binance.vision."""
        base = normalize_base_asset(base_asset)
        binance_sym = to_binance_symbol(base)
        pair = self.ensure_pair(account, base)
        months = iter_months(start_ym, end_ym)

        stats = {
            'symbol': pair.symbol,
            'binance_symbol': binance_sym,
            'candles': 0,
            'funding': 0,
            'oi': 0,
            'kline_files': 0,
            'funding_files': 0,
            'oi_files': 0,
        }

        # 1. Monthly Klines
        kline_urls = [
            f"{BINANCE_VISION_BASE}/monthly/klines/{binance_sym}/{timeframe}/"
            f"{binance_sym}-{timeframe}-{y:04d}-{m:02d}.zip"
            for y, m in months
        ]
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
    ) -> dict:
        """Import OHLCV from a local CSV or ZIP file (e.g. btc-cycle-data / CryptoDataDownload)."""
        path = Path(file_path)
        if not path.exists():
            raise FileNotFoundError(f"Файл не найден: {path}")

        pair = self.ensure_pair(account, base_asset)
        if path.suffix.lower() == '.zip':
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
        if header_idx is not None:
            header = [c.strip().lower() for c in raw_rows[header_idx]]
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
            # Headerless Binance-style CSV: ts, open, high, low, close, volume
            for ts, o, h, l, c, v in parse_binance_klines_rows(raw_rows):
                if start_dt and ts < start_dt:
                    continue
                if end_dt and ts > end_dt:
                    continue
                parsed_rows.append((ts, o, h, l, c, v))

        aggregated = resample_ohlcv(parsed_rows, timeframe)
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

        pair = self.ensure_pair(account, base_asset)
        table = pq.read_table(path)
        cols = {name.lower(): name for name in table.column_names}
        ts_name = next((cols[k] for k in ('timestamp', 'open_time', 'datetime', 'date', 'time') if k in cols), None)
        if not ts_name or not all(k in cols for k in ('open', 'high', 'low', 'close')):
            raise ValueError(f"Не найдены обязательные колонки OHLCV в {path.name}: {table.column_names}")

        ts_vals = table[ts_name].to_pylist()
        o_vals = table[cols['open']].to_pylist()
        h_vals = table[cols['high']].to_pylist()
        l_vals = table[cols['low']].to_pylist()
        c_vals = table[cols['close']].to_pylist()
        v_key = next((k for k in cols if k.startswith('volume') or k == 'vol'), None)
        v_vals = table[cols[v_key]].to_pylist() if v_key else [0] * len(ts_vals)

        parsed_rows = []
        for raw_ts, ro, rh, rl, rc, rv in zip(ts_vals, o_vals, h_vals, l_vals, c_vals, v_vals):
            ts = raw_ts if isinstance(raw_ts, datetime) else parse_timestamp_utc(raw_ts)
            if ts is None:
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=dt_timezone.utc)
            o, h, l, c, v = (_parse_decimal(x) for x in (ro, rh, rl, rc, rv))
            if None in (o, h, l, c) or v is None:
                continue
            if start_dt and ts < start_dt:
                continue
            if end_dt and ts > end_dt:
                continue
            parsed_rows.append((ts, o, h, l, c, v))

        aggregated = resample_ohlcv(parsed_rows, timeframe)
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
                    continue
                resp.raise_for_status()
                payload = resp.json()
            except (requests.RequestException, ValueError) as exc:
                logger.debug("Yahoo fetch failed for %s: %s", ticker, exc)
                continue

            results = (payload.get('chart') or {}).get('result') or []
            if not results:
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
                out[d] = (
                    o_dec if o_dec and o_dec > 0 else c_dec,
                    h_dec if h_dec and h_dec > 0 else c_dec,
                    l_dec if l_dec and l_dec > 0 else c_dec,
                    c_dec,
                    v_dec if v_dec and v_dec >= 0 else Decimal('0'),
                )
            if out:
                return out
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
    ) -> dict:
        """
        Backfill pre-exchange deep daily (1d) candles from Yahoo Finance (OHLCV)
        and CoinMetrics Community CSV (PriceUSD fallback for earliest years).

        Never overwrites existing 1d candles already in DB (e.g. Binance Futures 2022+).
        """
        end_d = end_date or datetime.now(tz=dt_timezone.utc).date()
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

