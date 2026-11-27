"""Fundamental macro & geopolitical data ingestion connectors (keyless & offline-resilient)."""

from __future__ import annotations

import csv
import hashlib
import io
import logging
import math
import os
import re
import struct
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Iterable
from urllib.parse import quote, quote_plus

import requests

from apps.decision.sources import KnowledgeSourcesService
from apps.market_data.models import GeopoliticalEvent, MacroSeriesPoint

logger = logging.getLogger(__name__)

FRED_SERIES: tuple[str, ...] = (
    'DCOILWTICO',
    'DCOILBRENTEU',
    'DTWEXBGS',
    'DGS10',
    'FEDFUNDS',
    'VIXCLS',
    'CPIAUCSL',
)

MONTHLY_FRED_SERIES: frozenset[str] = frozenset({'CPIAUCSL', 'FEDFUNDS'})

FRED_API_URL = 'https://api.stlouisfed.org/fred/series/observations'
FRED_CSV_URL = 'https://fred.stlouisfed.org/graph/fredgraph.csv?id={code}'
DEFAULT_GPR_INDEX_URL = 'https://www.matteoiacoviello.com/gpr_files/data_gpr_daily_recent.dta'
DEFILLAMA_STABLECOINS_URL = 'https://stablecoins.llama.fi/stablecoincharts/all'
FNG_URL = 'https://api.alternative.me/fng/'
GDELT_DOC_URL = 'https://api.gdeltproject.org/api/v2/doc/doc'
ACLED_API_URL = 'https://api.acleddata.com/acled/read'

HTTP_TIMEOUT = 20
HTTP_HEADERS = {'User-Agent': 'NautilusTerminal/1.0 (+https://localhost)'}
DECIMAL_QUANT = Decimal('0.000001')
GDELT_MIN_INTERVAL_SEC = 5.5
GDELT_429_RETRY_SEC = 6.0
GDELT_MAX_RETRIES = 2

GDELT_TOPIC_QUERIES: tuple[tuple[str, str], ...] = (
    ('oil_energy', '(oil OR crude OR OPEC OR Hormuz OR pipeline) (supply OR disruption OR blockade OR shock)'),
    ('armed_conflict', '(war OR airstrike OR missile OR military OR invasion) (escalation OR attack OR strike)'),
    ('sanctions_trade', '(sanctions OR tariff OR embargo OR "export controls") (trade OR energy OR finance)'),
)

REGION_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ('middle_east', (
        'iran', 'israel', 'gaza', 'lebanon', 'syria', 'iraq', 'yemen', 'houthi',
        'hormuz', 'red sea', 'saudi', 'uae', 'qatar', 'opec', 'middle east',
    )),
    ('eastern_europe', (
        'ukraine', 'russia', 'belarus', 'black sea', 'crimea', 'donbas', 'kyiv', 'moscow',
    )),
    ('asia_pacific', (
        'china', 'taiwan', 'south china sea', 'north korea', 'japan', 'india', 'pakistan', 'asia',
    )),
    ('north_america', (
        'united states', 'u.s.', 'us', 'washington', 'federal reserve', 'canada', 'mexico',
    )),
    ('europe', (
        'europe', 'european union', 'eu', 'germany', 'france', 'uk', 'britain', 'nato',
    )),
    ('latin_america', (
        'venezuela', 'brazil', 'argentina', 'colombia', 'latin america',
    )),
    ('africa', (
        'sudan', 'libya', 'nigeria', 'somalia', 'sahel', 'africa',
    )),
)

HIGH_SEVERITY_KEYWORDS = (
    'war', 'missile', 'airstrike', 'nuclear', 'blockade', 'invasion',
    'strait of hormuz', 'embargo', 'attack', 'strike', 'escalation',
)
MEDIUM_SEVERITY_KEYWORDS = (
    'sanctions', 'tariff', 'conflict', 'disruption', 'tension', 'crisis',
    'warning', 'threat', 'military', 'pipeline', 'opec',
)

REGION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (
        region,
        re.compile(
            '|'.join(rf'(?<!\w){re.escape(kw)}(?!\w)' for kw in keywords),
            re.IGNORECASE,
        ),
    )
    for region, keywords in REGION_KEYWORDS
)

_SENSITIVE_QUERY_PARAM_RE = re.compile(
    r'(?i)(?:(?<=[?&])|\b)(api_key|key|email|token|access_token|secret)=([^&\s\'"]+)'
)


def _sanitize_error_message(msg: object, secrets: Iterable[str] = ()) -> str:
    """Redact API keys, emails, and auth tokens from exception and log strings."""
    text = str(msg or '')
    if not text:
        return ''
    text = _SENSITIVE_QUERY_PARAM_RE.sub(r'\1=***', text)
    candidate_secrets = [
        os.getenv('FRED_API_KEY') or '',
        os.getenv('ACLED_API_KEY') or '',
        os.getenv('ACLED_EMAIL') or '',
        *secrets,
    ]
    for raw_secret in candidate_secrets:
        secret = (raw_secret or '').strip()
        if len(secret) < 3:
            continue
        for variant in {secret, quote(secret, safe=''), quote_plus(secret)}:
            if variant and variant in text:
                text = text.replace(variant, '***')
    return text


def _end_of_day_utc(obs_date: date) -> datetime:
    return datetime(obs_date.year, obs_date.month, obs_date.day, 23, 59, 59, tzinfo=timezone.utc)


def _cutoff_date(backfill_days: int) -> date | None:
    if backfill_days is None or backfill_days <= 0:
        return None
    return datetime.now(timezone.utc).date() - timedelta(days=int(backfill_days))


def _parse_decimal(raw) -> Decimal | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text == '.' or text.lower() in ('nan', 'null', 'none', 'na', 'n/a'):
        return None
    try:
        value = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite():
        return None
    return value.quantize(DECIMAL_QUANT)


def _parse_date_flexible(raw: str) -> date | None:
    text = (raw or '').strip()
    if not text:
        return None
    for fmt in ('%Y-%m-%d', '%Y%m%d', '%m/%d/%Y', '%Y/%m/%d'):
        try:
            return datetime.strptime(text[:10], fmt).date()
        except ValueError:
            continue
    return None


def _parse_gdelt_datetime(raw: str) -> datetime:
    text = (raw or '').strip()
    for fmt in ('%Y%m%dT%H%M%SZ', '%Y%m%d%H%M%S', '%Y-%m-%dT%H:%M:%SZ'):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return datetime.now(timezone.utc)


def _classify_region(*texts: str) -> str:
    combined = ' '.join(t for t in texts if t)
    for region, pattern in REGION_PATTERNS:
        if pattern.search(combined):
            return region
    return 'global'


def _estimate_severity(title: str, topic: str, tone: float | None = None) -> int:
    text = (title or '').lower()
    score = 2 if topic in ('armed_conflict', 'oil_energy') else 1
    if any(kw in text for kw in HIGH_SEVERITY_KEYWORDS):
        score += 2
    elif any(kw in text for kw in MEDIUM_SEVERITY_KEYWORDS):
        score += 1
    if tone is not None:
        if tone <= -6.0:
            score += 1
        elif tone <= -3.0:
            score = max(score, 2)
    return max(1, min(5, score))


def _extract_tag(raw_bytes: bytes, tag: str) -> bytes:
    start_tag = f'<{tag}>'.encode('ascii')
    end_tag = f'</{tag}>'.encode('ascii')
    start = raw_bytes.find(start_tag)
    if start < 0:
        raise ValueError(f"Stata .dta missing <{tag}> section")
    start += len(start_tag)
    end = raw_bytes.find(end_tag, start)
    if end < 0:
        raise ValueError(f"Stata .dta missing </{tag}> section")
    return raw_bytes[start:end]


def _parse_stata_dta_rows(raw_bytes: bytes) -> list[dict[str, object]]:
    """Parse modern XML-wrapped Stata .dta (releases 117/118/119) with stdlib struct only."""
    byteorder_raw = _extract_tag(raw_bytes, 'byteorder').decode('ascii', 'replace').strip().upper()
    endian = '<' if byteorder_raw == 'LSF' else '>'

    k_raw = _extract_tag(raw_bytes, 'K')
    n_raw = _extract_tag(raw_bytes, 'N')
    k = struct.unpack(f'{endian}H', k_raw)[0]
    n = struct.unpack(f'{endian}Q' if len(n_raw) == 8 else f'{endian}I', n_raw)[0]
    if k <= 0 or n <= 0:
        return []

    vt_raw = _extract_tag(raw_bytes, 'variable_types')
    vtypes = struct.unpack(f'{endian}{k}H', vt_raw)
    vn_raw = _extract_tag(raw_bytes, 'varnames')
    slot_len = max(1, len(vn_raw) // k)
    vnames = [
        vn_raw[i * slot_len:(i + 1) * slot_len].split(b'\x00', 1)[0].decode('utf-8', 'replace').strip()
        for i in range(k)
    ]

    fmt_parts: list[str] = [endian]
    col_specs: list[tuple[str, str]] = []
    for name, vt in zip(vnames, vtypes):
        if 1 <= vt <= 2045:
            fmt_parts.append(f'{vt}s')
            col_specs.append((name, 'str'))
        elif vt == 32768:
            fmt_parts.append('8s')
            col_specs.append((name, 'strl'))
        elif vt == 65530:
            fmt_parts.append('b')
            col_specs.append((name, 'byte'))
        elif vt == 65529:
            fmt_parts.append('h')
            col_specs.append((name, 'int'))
        elif vt == 65528:
            fmt_parts.append('i')
            col_specs.append((name, 'long'))
        elif vt == 65527:
            fmt_parts.append('f')
            col_specs.append((name, 'float'))
        elif vt == 65526:
            fmt_parts.append('d')
            col_specs.append((name, 'double'))
        else:
            raise ValueError(f"Unsupported Stata variable type code {vt} for column {name}")

    row_struct = struct.Struct(''.join(fmt_parts))
    data_raw = _extract_tag(raw_bytes, 'data')
    expected_bytes = n * row_struct.size
    if len(data_raw) < expected_bytes:
        raise ValueError(f"Truncated Stata .dta <data> section: {len(data_raw)} < {expected_bytes}")

    rows: list[dict[str, object]] = []
    for idx in range(n):
        offset = idx * row_struct.size
        unpacked = row_struct.unpack_from(data_raw, offset)
        row_dict: dict[str, object] = {}
        for (name, kind), val in zip(col_specs, unpacked):
            if kind == 'str':
                row_dict[name] = val.split(b'\x00', 1)[0].decode('utf-8', 'replace').strip()
            elif kind == 'strl':
                row_dict[name] = ''
            elif kind == 'byte':
                row_dict[name] = None if val >= 101 else val
            elif kind == 'int':
                row_dict[name] = None if val >= 32741 else val
            elif kind == 'long':
                row_dict[name] = None if val >= 2147483621 else val
            elif kind == 'float':
                row_dict[name] = None if (not math.isfinite(val) or val >= 1.7e38) else val
            elif kind == 'double':
                row_dict[name] = None if (not math.isfinite(val) or val >= 8.988e307) else val
        rows.append(row_dict)
    return rows


def _upsert_macro_points(points: list[MacroSeriesPoint]) -> int:
    if not points:
        return 0
    deduped: dict[tuple[str, date], MacroSeriesPoint] = {}
    for pt in points:
        deduped[(pt.series_code, pt.observation_date)] = pt
    batch = list(deduped.values())
    MacroSeriesPoint.objects.bulk_create(
        batch,
        batch_size=500,
        update_conflicts=True,
        unique_fields=['series_code', 'observation_date'],
        update_fields=['source', 'published_at', 'value'],
    )
    return len(batch)


class FundamentalIngestionService:
    """Fetches and persists macro time series and geopolitical events."""

    @classmethod
    def sync_fred(
        cls,
        backfill_days: int = 1825,
        series: tuple[str, ...] = FRED_SERIES,
    ) -> dict:
        api_key = (os.getenv('FRED_API_KEY') or '').strip()
        cutoff = _cutoff_date(backfill_days)
        per_series: dict[str, int] = {}
        errors: dict[str, str] = {}
        total_count = 0

        for code in series:
            try:
                rows: list[tuple[date, Decimal]] = []
                if api_key:
                    params = {
                        'series_id': code,
                        'api_key': api_key,
                        'file_type': 'json',
                    }
                    if cutoff is not None:
                        params['observation_start'] = cutoff.isoformat()
                    resp = requests.get(
                        FRED_API_URL,
                        params=params,
                        headers=HTTP_HEADERS,
                        timeout=HTTP_TIMEOUT,
                    )
                    resp.raise_for_status()
                    payload = resp.json() or {}
                    for obs in payload.get('observations', []):
                        obs_date = _parse_date_flexible(obs.get('date', ''))
                        val = _parse_decimal(obs.get('value'))
                        if obs_date is None or val is None:
                            continue
                        if cutoff is not None and obs_date < cutoff:
                            continue
                        rows.append((obs_date, val))
                else:
                    url = FRED_CSV_URL.format(code=code)
                    resp = requests.get(url, headers=HTTP_HEADERS, timeout=HTTP_TIMEOUT)
                    resp.raise_for_status()
                    reader = csv.reader(io.StringIO(resp.text))
                    next(reader, None)  # header
                    for line in reader:
                        if len(line) < 2:
                            continue
                        obs_date = _parse_date_flexible(line[0])
                        val = _parse_decimal(line[1])
                        if obs_date is None or val is None:
                            continue
                        if cutoff is not None and obs_date < cutoff:
                            continue
                        rows.append((obs_date, val))

                points: list[MacroSeriesPoint] = []
                for obs_date, val in rows:
                    pub_date = obs_date + timedelta(days=15) if code in MONTHLY_FRED_SERIES else obs_date
                    points.append(
                        MacroSeriesPoint(
                            series_code=code,
                            source='fred',
                            observation_date=obs_date,
                            published_at=_end_of_day_utc(pub_date),
                            value=val,
                        )
                    )
                upserted = _upsert_macro_points(points)
                per_series[code] = upserted
                total_count += upserted
            except Exception as exc:
                safe_err = _sanitize_error_message(exc, secrets=(api_key,))
                logger.warning("FRED sync failed for %s: %s", code, safe_err)
                errors[code] = safe_err

        if errors and total_count == 0 and len(errors) == len(series):
            first_code, first_err = next(iter(errors.items()))
            raise RuntimeError(f"FRED sync failed ({first_code}): {first_err}") from None

        return {
            'source': 'fred',
            'count': total_count,
            'series': per_series,
            'errors': errors,
        }

    @classmethod
    def sync_gpr_index(cls, backfill_days: int = 1825) -> dict:
        url = (os.getenv('GPR_INDEX_URL') or '').strip() or DEFAULT_GPR_INDEX_URL
        cutoff = _cutoff_date(backfill_days)
        resp = requests.get(url, headers=HTTP_HEADERS, timeout=HTTP_TIMEOUT)
        resp.raise_for_status()

        raw_content = getattr(resp, 'content', None)
        if isinstance(raw_content, (bytes, bytearray)) and raw_content.lstrip().startswith(b'<stata_dta>'):
            raw_rows = _parse_stata_dta_rows(bytes(raw_content))
            fieldnames = list(raw_rows[0].keys()) if raw_rows else []
        else:
            if isinstance(raw_content, (bytes, bytearray)):
                csv_text = bytes(raw_content).decode('utf-8-sig', errors='replace')
            else:
                csv_text = (resp.text or '').lstrip('\ufeff')
            reader = csv.DictReader(io.StringIO(csv_text))
            fieldnames = reader.fieldnames or []
            raw_rows = list(reader)

        lower_map = {name.strip().lower(): name for name in fieldnames if name}

        date_col = lower_map.get('day') or lower_map.get('date')
        val_col = lower_map.get('gprd') or lower_map.get('gpr')
        if not date_col or not val_col:
            raise ValueError(f"GPR dataset missing expected date/GPR columns: {fieldnames}")

        points: list[MacroSeriesPoint] = []
        for row in raw_rows:
            raw_date = row.get(date_col, '')
            if isinstance(raw_date, (int, float)):
                raw_date_str = str(int(raw_date))
            else:
                raw_date_str = str(raw_date or '')
            obs_date = _parse_date_flexible(raw_date_str)
            val = _parse_decimal(row.get(val_col))
            if obs_date is None or val is None:
                continue
            if cutoff is not None and obs_date < cutoff:
                continue
            points.append(
                MacroSeriesPoint(
                    series_code='GPR_INDEX',
                    source='gpr',
                    observation_date=obs_date,
                    published_at=_end_of_day_utc(obs_date),
                    value=val,
                )
            )

        count = _upsert_macro_points(points)
        return {'source': 'gpr', 'count': count}

    @classmethod
    def sync_defillama_stablecoins(cls, backfill_days: int = 1825) -> dict:
        cutoff = _cutoff_date(backfill_days)
        resp = requests.get(
            DEFILLAMA_STABLECOINS_URL,
            headers=HTTP_HEADERS,
            timeout=HTTP_TIMEOUT,
        )
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, list):
            raise ValueError("DefiLlama stablecoincharts response is not a list")

        points: list[MacroSeriesPoint] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            raw_ts = item.get('date')
            if raw_ts is None:
                continue
            try:
                obs_date = datetime.fromtimestamp(int(float(raw_ts)), tz=timezone.utc).date()
            except (ValueError, TypeError, OSError):
                continue
            if cutoff is not None and obs_date < cutoff:
                continue

            raw_val = None
            circ_usd = item.get('totalCirculatingUSD')
            if isinstance(circ_usd, dict):
                if 'peggedUSD' in circ_usd:
                    raw_val = circ_usd.get('peggedUSD')
                else:
                    numeric_vals = [float(v) for v in circ_usd.values() if isinstance(v, (int, float))]
                    if numeric_vals:
                        raw_val = sum(numeric_vals)
            elif isinstance(circ_usd, (int, float, str)):
                raw_val = circ_usd
            if raw_val is None:
                circ = item.get('totalCirculating')
                if isinstance(circ, dict):
                    raw_val = circ.get('peggedUSD')

            val = _parse_decimal(raw_val)
            if val is None:
                continue
            points.append(
                MacroSeriesPoint(
                    series_code='STABLECOIN_MCAP_USD',
                    source='defillama',
                    observation_date=obs_date,
                    published_at=_end_of_day_utc(obs_date),
                    value=val,
                )
            )

        count = _upsert_macro_points(points)
        return {'source': 'defillama', 'count': count}

    @classmethod
    def sync_fear_and_greed(cls, backfill_days: int = 1825) -> dict:
        cutoff = _cutoff_date(backfill_days)
        limit = max(1, int(backfill_days)) if backfill_days and backfill_days > 0 else 0
        url = f"{FNG_URL}?limit={limit}&format=json"
        resp = requests.get(url, headers=HTTP_HEADERS, timeout=HTTP_TIMEOUT)
        resp.raise_for_status()
        payload = resp.json() or {}
        items = payload.get('data', [])

        points: list[MacroSeriesPoint] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            raw_ts = item.get('timestamp')
            val = _parse_decimal(item.get('value'))
            if raw_ts is None or val is None:
                continue
            try:
                obs_date = datetime.fromtimestamp(int(float(raw_ts)), tz=timezone.utc).date()
            except (ValueError, TypeError, OSError):
                continue
            if cutoff is not None and obs_date < cutoff:
                continue
            points.append(
                MacroSeriesPoint(
                    series_code='CRYPTO_FNG',
                    source='alternative_me',
                    observation_date=obs_date,
                    published_at=_end_of_day_utc(obs_date),
                    value=val,
                )
            )

        count = _upsert_macro_points(points)
        return {'source': 'alternative_me', 'count': count}

    @classmethod
    def sync_gdelt_events(cls, timespan: str = '72h') -> dict:
        seen_ids: set[str] = set()
        upserted = 0
        per_topic: dict[str, int] = {}

        for idx, (topic, query) in enumerate(GDELT_TOPIC_QUERIES):
            if idx > 0 and GDELT_MIN_INTERVAL_SEC > 0:
                time.sleep(GDELT_MIN_INTERVAL_SEC)
            resp = None
            for attempt in range(GDELT_MAX_RETRIES + 1):
                resp = requests.get(
                    GDELT_DOC_URL,
                    params={
                        'query': query,
                        'mode': 'ArtList',
                        'maxrecords': 50,
                        'format': 'json',
                        'timespan': timespan,
                    },
                    headers=HTTP_HEADERS,
                    timeout=HTTP_TIMEOUT,
                )
                if getattr(resp, 'status_code', None) == 429 and attempt < GDELT_MAX_RETRIES:
                    retry_hdr = (getattr(resp, 'headers', None) or {}).get('Retry-After')
                    try:
                        wait_sec = max(1.0, min(float(retry_hdr), 30.0)) if retry_hdr is not None else GDELT_429_RETRY_SEC
                    except (ValueError, TypeError):
                        wait_sec = GDELT_429_RETRY_SEC
                    time.sleep(wait_sec)
                    continue
                resp.raise_for_status()
                break
            payload = resp.json() or {}
            articles = payload.get('articles') or []
            topic_count = 0

            for art in articles:
                if not isinstance(art, dict):
                    continue
                url = (art.get('url') or '').strip()
                title = (art.get('title') or '').strip()
                if not title and not url:
                    continue
                ext_key = f"gdelt:{url or title}"
                external_id = hashlib.sha256(ext_key.encode('utf-8')).hexdigest()[:40]
                if external_id in seen_ids:
                    continue
                seen_ids.add(external_id)

                published_at = _parse_gdelt_datetime(art.get('seendate', ''))
                tone_val = None
                if art.get('tone') is not None:
                    try:
                        tone_val = float(art['tone'])
                    except (ValueError, TypeError):
                        tone_val = None

                region = _classify_region(title, art.get('sourcecountry', ''), art.get('domain', ''))
                severity = _estimate_severity(title, topic, tone=tone_val)
                summary_parts = [
                    p for p in (art.get('domain', ''), art.get('sourcecountry', '')) if p
                ]
                summary = ' | '.join(summary_parts)

                GeopoliticalEvent.objects.update_or_create(
                    external_id=external_id,
                    defaults={
                        'source': 'gdelt',
                        'event_date': published_at.date(),
                        'published_at': published_at,
                        'region': region,
                        'topic': topic,
                        'title': (title or url)[:300],
                        'summary': summary,
                        'severity': severity,
                        'tone': tone_val,
                        'url': url[:500],
                    },
                )
                upserted += 1
                topic_count += 1

            per_topic[topic] = topic_count

        return {'source': 'gdelt', 'count': upserted, 'topics': per_topic}

    @classmethod
    def sync_acled_events(cls, days: int = 30) -> dict:
        api_key = (os.getenv('ACLED_API_KEY') or '').strip()
        email = (os.getenv('ACLED_EMAIL') or '').strip()
        if not api_key or not email:
            return {'skipped': True, 'count': 0}

        since = (datetime.now(timezone.utc).date() - timedelta(days=max(1, int(days)))).isoformat()
        try:
            resp = requests.get(
                ACLED_API_URL,
                params={
                    'key': api_key,
                    'email': email,
                    'event_date': since,
                    'event_date_where': '>=',
                    'limit': 500,
                },
                headers=HTTP_HEADERS,
                timeout=HTTP_TIMEOUT,
            )
            resp.raise_for_status()
        except Exception as exc:
            safe_msg = _sanitize_error_message(exc, secrets=(api_key, email))
            logger.warning("ACLED sync failed: %s", safe_msg)
            if isinstance(exc, requests.RequestException):
                raise type(exc)(
                    safe_msg,
                    response=getattr(exc, 'response', None),
                    request=getattr(exc, 'request', None),
                ) from None
            raise RuntimeError(safe_msg) from None
        payload = resp.json() or {}
        rows = payload.get('data') or []
        upserted = 0

        for row in rows:
            if not isinstance(row, dict):
                continue
            event_id = str(row.get('event_id_cnty') or row.get('data_id') or '').strip()
            obs_date = _parse_date_flexible(str(row.get('event_date') or ''))
            if not event_id or obs_date is None:
                continue
            external_id = f"acled:{event_id}"[:128]
            try:
                fatalities = int(row.get('fatalities') or 0)
            except (ValueError, TypeError):
                fatalities = 0
            country = str(row.get('country') or '').strip()
            event_type = str(row.get('event_type') or 'Armed conflict').strip()
            notes = str(row.get('notes') or '').strip()
            title = f"{event_type} ({country})" if country else event_type
            region = _classify_region(country, str(row.get('region') or ''), notes)
            severity = 5 if fatalities >= 20 else (4 if fatalities >= 5 else (3 if fatalities >= 1 else 2))

            GeopoliticalEvent.objects.update_or_create(
                external_id=external_id,
                defaults={
                    'source': 'acled',
                    'event_date': obs_date,
                    'published_at': _end_of_day_utc(obs_date),
                    'region': region,
                    'topic': 'armed_conflict',
                    'title': title[:300],
                    'summary': notes[:2000],
                    'severity': severity,
                    'fatalities': fatalities,
                },
            )
            upserted += 1

        return {'source': 'acled', 'skipped': False, 'count': upserted}

    @classmethod
    def sync_all(
        cls,
        backfill_days: int = 90,
        include_daily: bool = True,
        only: Iterable[str] | None = None,
    ) -> dict:
        all_connectors = ('fred', 'gpr', 'defillama', 'fng', 'gdelt', 'acled', 'rss')
        if only is not None:
            selected = [name.strip().lower() for name in only if name and name.strip()]
        elif include_daily:
            selected = list(all_connectors)
        else:
            selected = ['gdelt', 'acled', 'rss']

        dispatch = {
            'fred': lambda: cls.sync_fred(backfill_days=backfill_days),
            'gpr': lambda: cls.sync_gpr_index(backfill_days=backfill_days),
            'defillama': lambda: cls.sync_defillama_stablecoins(backfill_days=backfill_days),
            'fng': lambda: cls.sync_fear_and_greed(backfill_days=backfill_days),
            'gdelt': lambda: cls.sync_gdelt_events(),
            'acled': lambda: cls.sync_acled_events(),
            'rss': lambda: KnowledgeSourcesService.sync_all(kinds=('rss',)),
        }

        results: dict[str, dict] = {}
        errors: dict[str, str] = {}
        total_count = 0

        for name in selected:
            fn = dispatch.get(name)
            if fn is None:
                errors[name] = f"Unknown connector: {name}"
                continue
            try:
                res = fn()
                results[name] = res
                if isinstance(res, dict):
                    if 'count' in res and isinstance(res['count'], int):
                        total_count += res['count']
                    elif 'synced' in res and isinstance(res['synced'], list):
                        total_count += sum(
                            int(item.get('count', 0))
                            for item in res['synced']
                            if isinstance(item, dict)
                        )
                    sub_errors = res.get('errors')
                    if sub_errors:
                        errors[name] = _sanitize_error_message(sub_errors)
            except Exception as exc:
                safe_err = _sanitize_error_message(exc)
                logger.warning("Fundamental connector '%s' failed: %s", name, safe_err)
                errors[name] = safe_err

        return {
            'results': results,
            'errors': errors,
            'total_count': total_count,
        }
