"""Бесплатный кэшированный сборщик BTC on-chain метрик для DCA Pifagor (без API-ключей).

Источники:
- CoinMetrics Community v4 (`community-api.coinmetrics.io/v4`): live (без лага)
  для `FlowInExUSD`/`FlowOutExUSD` (Exchange Netflow 7d), `HashRate` (Hash Ribbons),
  `IssTotUSD` (Puell Multiple 365d) и `CapMVRVCur` (справочно).
- BGeometrics (`bitcoin-data.com/v1`): бесплатные JSON-эндпоинты для
  `MVRV Z-Score`, `SOPR`, `NUPL`, `Puell Multiple` (резерв), `LTH-SOPR`,
  `Reserve Risk`, `RHODL Ratio`, `Thermocap Multiple` (часть отдаёт бесплатный 7д лаг).
- Mempool.space (`mempool.space/api/v1/mining/hashrate/3m`): резерв для Hash Ribbons.

Снимок кэшируется в память и на диск (`memory/knowledge/dca_pifagor_onchain.json`)
с TTL 6 часов, чтобы `/api/terminal/chart/` никогда не блокировался на сеть.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from django.conf import settings

from scheduler_safety.integration.onchain import LeaseBoundOperationAborted
from scheduler_safety.types import ReasonCode

logger = logging.getLogger(__name__)

ONCHAIN_CACHE_TTL_SEC = 6 * 3600
_USER_AGENT = 'Nautilus/1.0'

_mem_lock = threading.RLock()
_mem_cache: dict | None = None
_mem_loaded_at: float = 0.0


def _check_before_request(before_request) -> None:
    if before_request is None:
        return
    try:
        allowed = bool(before_request())
    except Exception:
        allowed = False
    if not allowed:
        raise LeaseBoundOperationAborted(ReasonCode.ONCHAIN_ABORTED)


def _cache_path() -> Path:
    return Path(settings.BASE_DIR) / 'memory' / 'knowledge' / 'dca_pifagor_onchain.json'


def _is_test_runtime() -> bool:
    if os.getenv('NAUTILUS_ONCHAIN_AUTO_FETCH') == '0':
        return True
    return 'test' in sys.argv or 'pytest' in sys.modules


def _safe_float(val) -> float | None:
    if val is None or val == '':
        return None
    try:
        num = float(val)
        return num if (num == num and abs(num) < float('inf')) else None
    except (TypeError, ValueError):
        return None


def _parse_iso_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace('Z', '+00:00'))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


def _cache_is_fresh(snapshot: dict | None, ttl_sec: int = ONCHAIN_CACHE_TTL_SEC) -> bool:
    if not isinstance(snapshot, dict):
        return False
    dt = _parse_iso_dt(snapshot.get('updated_at'))
    if dt is None:
        return False
    effective_ttl = ttl_sec if snapshot.get('bgeometrics_complete', True) else min(ttl_sec, 3600)
    return (datetime.now(timezone.utc) - dt).total_seconds() < effective_ttl


def fetch_coinmetrics_v4_btc(timeout: float = 8.0, *, before_request=None) -> dict[str, dict]:
    """Запрашивает дневные BTC-метрики CoinMetrics Community v4 одним HTTP-запросом."""
    _check_before_request(before_request)
    start_date = (datetime.now(timezone.utc) - timedelta(days=380)).strftime('%Y-%m-%d')
    metrics_param = 'CapMVRVCur,FlowInExUSD,FlowOutExUSD,HashRate,IssTotUSD'
    url = (
        'https://community-api.coinmetrics.io/v4/timeseries/asset-metrics'
        f'?assets=btc&metrics={metrics_param}&frequency=1d&start_time={start_date}&page_size=500'
    )
    resp = requests.get(url, timeout=timeout, headers={'User-Agent': _USER_AGENT})
    resp.raise_for_status()
    rows = (resp.json() or {}).get('data') or []
    if not rows:
        return {}

    netflows: list[tuple[str, float]] = []
    hashrates: list[tuple[str, float]] = []
    issuances: list[tuple[str, float]] = []
    mvrv_last: tuple[str, float] | None = None

    for row in rows:
        day = str(row.get('time') or '')[:10]
        if not day:
            continue
        f_in = _safe_float(row.get('FlowInExUSD'))
        f_out = _safe_float(row.get('FlowOutExUSD'))
        if f_in is not None and f_out is not None:
            netflows.append((day, f_in - f_out))
        hr = _safe_float(row.get('HashRate'))
        if hr is not None and hr > 0:
            hashrates.append((day, hr))
        iss = _safe_float(row.get('IssTotUSD'))
        if iss is not None and iss > 0:
            issuances.append((day, iss))
        mvrv = _safe_float(row.get('CapMVRVCur'))
        if mvrv is not None:
            mvrv_last = (day, mvrv)

    out: dict[str, dict] = {}
    if len(netflows) >= 7:
        net_7d = sum(v for _, v in netflows[-7:])
        out['exchange_netflow'] = {
            'value': round(net_7d, 2),
            'as_of': netflows[-1][0],
            'delayed': False,
            'source': 'CoinMetrics v4',
        }

    if len(hashrates) >= 60:
        vals = [v for _, v in hashrates]
        sma30_series = [
            sum(vals[i - 29:i + 1]) / 30.0
            for i in range(59, len(vals))
        ]
        sma60_series = [
            sum(vals[i - 59:i + 1]) / 60.0
            for i in range(59, len(vals))
        ]
        cur30 = sma30_series[-1]
        cur60 = sma60_series[-1]
        ratio = cur30 / cur60 if cur60 > 0 else None
        recent_cross = any(
            sma30_series[j - 1] <= sma60_series[j - 1] and sma30_series[j] > sma60_series[j]
            for j in range(max(1, len(sma30_series) - 14), len(sma30_series))
        )
        if ratio is not None:
            out['hash_ribbons'] = {
                'value': round(ratio, 4),
                'triggered': bool(cur30 <= cur60 or recent_cross),
                'as_of': hashrates[-1][0],
                'delayed': False,
                'source': 'CoinMetrics v4',
            }

    if len(issuances) >= 200:
        window = [v for _, v in issuances[-365:]]
        mean_iss = sum(window) / len(window)
        if mean_iss > 0:
            puell = window[-1] / mean_iss
            out['puell_multiple'] = {
                'value': round(puell, 4),
                'as_of': issuances[-1][0],
                'delayed': False,
                'source': 'CoinMetrics v4',
            }

    if mvrv_last is not None:
        out['_mvrv_ratio_live'] = {
            'value': round(mvrv_last[1], 4),
            'as_of': mvrv_last[0],
            'delayed': False,
            'source': 'CoinMetrics v4',
        }

    return out


def fetch_mempool_hash_ribbons(timeout: float = 8.0, *, before_request=None) -> dict | None:
    """Резервный расчёт Hash Ribbons через бесплатный API mempool.space."""
    _check_before_request(before_request)
    url = 'https://mempool.space/api/v1/mining/hashrate/3m'
    resp = requests.get(url, timeout=timeout, headers={'User-Agent': _USER_AGENT})
    resp.raise_for_status()
    rows = (resp.json() or {}).get('hashrates') or []
    pts: list[tuple[str, float]] = []
    for item in rows:
        ts = item.get('timestamp')
        hr = _safe_float(item.get('avgHashrate'))
        if ts and hr is not None and hr > 0:
            day = datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime('%Y-%m-%d')
            pts.append((day, hr))
    if len(pts) < 60:
        return None
    vals = [v for _, v in pts]
    sma30_series = [sum(vals[i - 29:i + 1]) / 30.0 for i in range(59, len(vals))]
    sma60_series = [sum(vals[i - 59:i + 1]) / 60.0 for i in range(59, len(vals))]
    cur30, cur60 = sma30_series[-1], sma60_series[-1]
    if cur60 <= 0:
        return None
    recent_cross = any(
        sma30_series[j - 1] <= sma60_series[j - 1] and sma30_series[j] > sma60_series[j]
        for j in range(max(1, len(sma30_series) - 14), len(sma30_series))
    )
    return {
        'value': round(cur30 / cur60, 4),
        'triggered': bool(cur30 <= cur60 or recent_cross),
        'as_of': pts[-1][0],
        'delayed': False,
        'source': 'mempool.space',
    }


_BGEOMETRICS_ENDPOINTS: tuple[tuple[str, str, str], ...] = (
    ('mvrv_z', 'mvrv-zscore/last', 'mvrvZscore'),
    ('sopr', 'sopr/last', 'sopr'),
    ('nupl', 'nupl/last', 'nupl'),
    ('puell_multiple', 'puell-multiple/last', 'puellMultiple'),
    ('lth_sopr', 'lth-sopr/last', 'lthSopr'),
    ('reserve_risk', 'reserve-risk/last', 'reserveRisk'),
    ('rhodl_ratio', 'rhodl-ratio/last', 'rhodlRatio'),
    ('thermocap_multiple', 'thermocap-multiple/last', 'thermocapMultiple'),
)


def fetch_bgeometrics_btc(
    timeout: float = 6.0,
    *,
    skip_keys: set[str] | tuple[str, ...] = (),
    missing_first: set[str] | tuple[str, ...] = (),
    before_request=None,
) -> dict[str, dict]:
    """Собирает бесплатные on-chain метрики BTC из bitcoin-data.com с учётом лимита 10 req/час."""
    skip_set = set(skip_keys or ())
    missing_set = set(missing_first or ())
    ordered = sorted(
        (item for item in _BGEOMETRICS_ENDPOINTS if item[0] not in skip_set),
        key=lambda item: (0 if item[0] in missing_set else 1),
    )
    out: dict[str, dict] = {}
    for key, path, field in ordered:
        _check_before_request(before_request)
        url = f'https://bitcoin-data.com/v1/{path}'
        try:
            resp = requests.get(url, timeout=timeout, headers={'User-Agent': _USER_AGENT})
            if resp.status_code == 429:
                logger.info('BGeometrics hourly rate limit reached; stopping batch cleanly')
                break
            resp.raise_for_status()
            payload = resp.json() or {}
            val = _safe_float(payload.get(field))
            if val is None:
                continue
            out[key] = {
                'value': round(val, 6),
                'as_of': str(payload.get('d') or '')[:10] or None,
                'delayed': bool(payload.get('delayed', False)),
                'source': 'BGeometrics',
            }
        except Exception as exc:
            logger.debug('BGeometrics metric %s unavailable: %s', key, exc)
    return out


def _read_disk_cache() -> dict | None:
    path = _cache_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else None
    except Exception as exc:
        logger.debug('Failed to read on-chain cache %s: %s', path, exc)
        return None


def _write_disk_cache(snapshot: dict, *, before_replace=None) -> None:
    path = _cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix('.json.tmp')
    try:
        tmp_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding='utf-8')
        if before_replace is not None:
            try:
                allowed = before_replace()
            except LeaseBoundOperationAborted:
                raise
            except Exception:
                allowed = False
            if not allowed:
                raise LeaseBoundOperationAborted(ReasonCode.ONCHAIN_ABORTED)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _build_onchain_snapshot(prev: dict | None, lease_refresh=None) -> dict:
    """Network phase: fetch metrics only, no disk/memory writes."""
    merged_metrics: dict[str, dict] = {}
    if isinstance(prev, dict) and isinstance(prev.get('metrics'), dict):
        merged_metrics.update(prev['metrics'])

    def _gate() -> None:
        if lease_refresh is None:
            return
        if not lease_refresh.before_network():
            raise LeaseBoundOperationAborted(
                getattr(lease_refresh, 'abort_reason', None) or ReasonCode.ONCHAIN_ABORTED
            )

    before_request = lease_refresh.before_network if lease_refresh is not None else None
    guard_kw = {'before_request': before_request} if lease_refresh is not None else {}

    cm_data: dict[str, dict] = {}
    try:
        _gate()
        cm_data = fetch_coinmetrics_v4_btc(**guard_kw)
    except LeaseBoundOperationAborted:
        raise
    except Exception as exc:
        logger.warning('CoinMetrics v4 on-chain fetch failed: %s', exc)

    skip_bg = {'puell_multiple'} if 'puell_multiple' in cm_data else set()
    missing_bg = {k for k, _, _ in _BGEOMETRICS_ENDPOINTS if k not in merged_metrics and k not in skip_bg}
    bg_data: dict[str, dict] = {}
    try:
        _gate()
        bg_data = fetch_bgeometrics_btc(skip_keys=skip_bg, missing_first=missing_bg, **guard_kw)
    except LeaseBoundOperationAborted:
        raise
    except Exception as exc:
        logger.warning('BGeometrics on-chain fetch failed: %s', exc)

    # BGeometrics сначала, CoinMetrics v4 перекрывает пересекающиеся live-данными без лага.
    merged_metrics.update(bg_data)
    merged_metrics.update(cm_data)

    if 'hash_ribbons' not in cm_data:
        try:
            _gate()
            mp = fetch_mempool_hash_ribbons(**guard_kw)
            if mp is not None:
                merged_metrics['hash_ribbons'] = mp
        except LeaseBoundOperationAborted:
            raise
        except Exception as exc:
            logger.debug('Mempool Hash Ribbons fallback failed: %s', exc)

    required_bg = {k for k, _, _ in _BGEOMETRICS_ENDPOINTS if k != 'puell_multiple'}
    return {
        'updated_at': datetime.now(timezone.utc).isoformat(),
        'asset': 'BTC',
        'bgeometrics_complete': required_bg.issubset(merged_metrics.keys()),
        'metrics': merged_metrics,
    }


def _persist_onchain_snapshot(snapshot: dict, *, before_replace=None) -> None:
    """Write phase: persist cache and update memory snapshot."""
    global _mem_cache, _mem_loaded_at
    try:
        _write_disk_cache(snapshot, before_replace=before_replace)
    except LeaseBoundOperationAborted:
        raise
    except Exception as exc:
        logger.warning('Failed to persist on-chain cache: %s', exc)
    with _mem_lock:
        _mem_cache = snapshot
        _mem_loaded_at = time.monotonic()


def refresh_onchain_snapshot(force: bool = False, *, lease_refresh=None) -> dict:
    """Обновляет кэш бесплатных BTC on-chain метрик и возвращает объединённый снимок.

    In safety mode the refresh is lease-bound: network calls are fenced before
    each request and the disk ``os.replace`` happens only after a final lease
    check. After ``lease_lost`` nothing is fetched or written and no retry is
    attempted. Direct calls without a configured safety contour keep legacy
    behavior for compatibility; launch channels never run unconfigured.
    """
    if lease_refresh is None:
        from scheduler_safety.integration.context import (
            get_active_lease,
            lease_config_required,
        )

        active = get_active_lease()
        if (
            active is not None
            and getattr(active, 'guard', None) is not None
            and getattr(active, 'handle', None) is not None
        ):
            lease_refresh = active.onchain_refresh()
        elif lease_config_required():
            raise LeaseBoundOperationAborted(ReasonCode.LEASE_REQUIRED)

    prev = _read_disk_cache()
    if not force and _cache_is_fresh(prev):
        with _mem_lock:
            _mem_cache = prev
            _mem_loaded_at = time.monotonic()
        return prev  # type: ignore[return-value]

    if lease_refresh is not None:
        holder: dict[str, dict] = {}

        def _network_call():
            snapshot = _build_onchain_snapshot(prev, lease_refresh)
            holder['snapshot'] = snapshot
            return snapshot

        def _write_call(snapshot):
            def before_replace():
                if not lease_refresh.before_write():
                    raise LeaseBoundOperationAborted(
                        lease_refresh.abort_reason or ReasonCode.ONCHAIN_ABORTED
                    )
                return True

            _persist_onchain_snapshot(snapshot, before_replace=before_replace)

        try:
            ok = lease_refresh.run_once(_network_call, _write_call)
        except LeaseBoundOperationAborted:
            logger.warning('On-chain refresh aborted: lease lost before network/write completed')
            return prev if isinstance(prev, dict) else (_read_disk_cache() or {})  # type: ignore[return-value]
        if not ok or 'snapshot' not in holder:
            return prev if isinstance(prev, dict) else (_read_disk_cache() or {})  # type: ignore[return-value]
        return holder['snapshot']

    snapshot = _build_onchain_snapshot(prev, None)
    _persist_onchain_snapshot(snapshot)
    return snapshot


def load_cached_onchain_snapshot(trigger_async_refresh: bool = True) -> dict | None:
    """Read-only on-chain snapshot access for web/request paths.

    Lease-unaware background refresh was removed in S4.3: web requests never
    spawn network/write threads. Refresh runs only inside a lease-bound
    scheduler cycle (see ``run_full_cycle``). The ``trigger_async_refresh``
    argument is kept for backward compatibility and intentionally ignored.
    """
    global _mem_cache, _mem_loaded_at

    now_mono = time.monotonic()
    with _mem_lock:
        if _mem_cache is not None and (now_mono - _mem_loaded_at) < 30.0:
            snap = _mem_cache
        else:
            snap = _read_disk_cache()
            if snap is not None:
                _mem_cache = snap
                _mem_loaded_at = now_mono
    return snap
