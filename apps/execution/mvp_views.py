"""Views & JSON APIs for Multi-Exchange Switcher, Cross-Exchange Arbitrage, Knowledge RAG, and MCP Agents."""

from __future__ import annotations

import json
import math
import shutil
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal

import ccxt
from django.contrib.auth.decorators import login_required
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings, UserTradingProfile
from apps.accounts.services import safe_int
from apps.core.models import SystemHeartbeat
from apps.core.runtime_manager import RuntimeServiceManager
from apps.decision.advisor import (
    AdvisorCancelledError,
    NautilusAdvisorService,
    cancel_advisor_request,
    get_advisor_queue_size,
    get_advisor_status,
)
from apps.decision.influencer_context import InfluencerContextService
from apps.decision.models import LLMProviderProfile
from apps.decision.provider_probe import probe_full, probe_quick
from apps.decision.provider_registry import (
    CLI_PROVIDER_BINARIES,
    CLI_PROVIDER_KINDS,
    clear_active_profile,
)
from apps.decision.rag import KnowledgeRAGService
from apps.decision.sources import KnowledgeSourcesService
from apps.execution.terminal_api import (
    _account_summary,
    _ensure_default_pairs,
    _error,
    _parse_json_body,
    _resolve_user_account,
)
from apps.execution.views import _as_of_iso, _freshness_warning
from apps.execution.models import SignalIdea, SignalReview
from apps.execution.signal_review import review_snapshot
from apps.exchanges.models import ExchangeAccount
from apps.market_data.fundamentals_ingestion import is_russian_text as _is_russian_title
from apps.market_data.models import Candle
from apps.market_data.quality import closed_candle_cutoff
from apps.strategies.arbitrage import DEFAULT_ARB_EXCHANGES, DEFAULT_ARB_SYMBOLS
from apps.strategies.studio import (
    ALL_MODE_PRESET_IDS,
    STRATEGY_MODE_TO_BUILTIN,
    StrategyStudioService,
)

POPULAR_EXCHANGES = (
    # В ccxt биржа Gate называется `gate`; идентификатор `gateio` удалён в 4.x,
    # и старый вариант молча выпадал из сканирования как ненайденный.
    'bybit', 'binance', 'okx', 'bitget', 'gate',
    'kucoin', 'mexc', 'htx', 'bingx', 'kraken',
)


# ---------------------------------------------------------------------------
# 1. Multi-exchange switcher for /terminal/ (keyless)
# ---------------------------------------------------------------------------

@login_required
@require_GET
def api_terminal_exchanges(request):
    query = str(request.GET.get('q') or '').strip().lower()
    all_ex = sorted(set(ccxt.exchanges))
    ordered = [ex for ex in POPULAR_EXCHANGES if ex in all_ex]
    rest = [ex for ex in all_ex if ex not in POPULAR_EXCHANGES]
    combined = ordered + rest
    if query:
        combined = [ex for ex in combined if query in ex]
    return JsonResponse({
        'ok': True,
        'exchanges': combined[:40],
        'popular': list(POPULAR_EXCHANGES),
    })


@login_required
@require_POST
def api_terminal_exchange_switch(request):
    try:
        data = _parse_json_body(request)
    except (ValueError, RuntimeError) as exc:
        return _error(exc, 400)

    exchange_id = str(data.get('exchange_id') or '').strip().lower()
    if not exchange_id or exchange_id not in ccxt.exchanges:
        return _error(f"Биржа '{exchange_id}' не найдена в CCXT.", 400)

    account = (
        ExchangeAccount.objects.filter(user=request.user, exchange_id=exchange_id)
        .order_by('id')
        .first()
    )
    created = False
    if account is None:
        if ExchangeAccount.objects.filter(user=request.user).count() >= 20:
            return _error("Достигнут лимит количества биржевых аккаунтов (20).", 400)
        account = ExchangeAccount.objects.create(
            user=request.user,
            name=f"{exchange_id.upper()} (Публичный)",
            exchange_id=exchange_id,
            balance_usdt=Decimal('1000.00'),
            is_testnet=False,
        )
        created = True

    _ensure_default_pairs(account)
    return JsonResponse({
        'ok': True,
        'created': created,
        'account': _account_summary(account),
    })


# ---------------------------------------------------------------------------
# 2. Cross-Exchange Arbitrage (/arbitrage/)
# ---------------------------------------------------------------------------

@login_required
def arbitrage_view(request):
    from apps.exchanges.models import TradingPair
    from apps.strategies.lab_jobs import LabJobManager
    from apps.strategies.models import ArbScan, LabJob

    accounts, account = _resolve_user_account(request.user, request.GET.get('account_id'))
    account_syms = list(
        TradingPair.objects.filter(exchange=account, is_active=True)
        .order_by('id')
        .values_list('symbol', flat=True)
    )
    merged_syms = list(dict.fromkeys([
        *DEFAULT_ARB_SYMBOLS,
        *(s for s in account_syms if '/' in s and '-' not in s),
    ]))[:10]

    # Источник данных для страницы — сохранённые снимки, а не процессный кэш.
    latest = ArbScan.objects.order_by('-created_at').first()
    cached_scan = None
    exchange_errors: dict = {}
    data_as_of = None
    if latest is not None:
        cached_scan = dict(latest.payload_json or {})
        exchange_errors = dict(latest.exchange_errors or {})
        cached_scan.setdefault('exchange_errors', exchange_errors)
        if latest.created_at is not None:
            data_as_of = latest.created_at.isoformat()
    if data_as_of is None and isinstance(cached_scan, dict) and cached_scan.get('scanned_at'):
        # Совместимость со старыми записями, где было только время суток.
        raw = str(cached_scan['scanned_at'])
        try:
            clock = datetime.strptime(raw, '%H:%M:%S UTC').time()
            data_as_of = datetime.combine(
                datetime.now(dt_timezone.utc).date(), clock, tzinfo=dt_timezone.utc,
            ).isoformat()
        except ValueError:
            data_as_of = _as_of_iso(raw)

    scan_history = []
    for row in ArbScan.objects.order_by('-created_at')[:10]:
        payload = row.payload_json if isinstance(row.payload_json, dict) else {}
        symbols = payload.get('symbols') or []
        if not isinstance(symbols, (list, tuple)):
            symbols = []
        if not symbols:
            symbols = [
                item.get('symbol') for item in (payload.get('price_opportunities') or [])
                if isinstance(item, dict) and item.get('symbol')
            ]
        prices = payload.get('price_opportunities') or []
        funds = payload.get('funding_opportunities') or []
        if not isinstance(prices, (list, tuple)):
            prices = []
        if not isinstance(funds, (list, tuple)):
            funds = []
        errors = row.exchange_errors if isinstance(row.exchange_errors, dict) else {}
        scan_history.append({
            'id': row.id,
            'created_display': row.created_at.strftime('%Y-%m-%d %H:%M') if row.created_at else '',
            'scanned_at': payload.get('scanned_at') or '',
            'quotes_count': int(row.quotes_count or 0),
            'symbols': ', '.join(str(s) for s in symbols),
            'first_symbol': str(symbols[0]) if symbols else '',
            'errors_count': len(errors),
            'actionable': sum(
                1 for item in (*prices, *funds)
                if isinstance(item, dict) and item.get('actionable')
            ),
        })

    job = LabJob.objects.filter(
        kind='arb_scan', created_by_id=request.user.id, account=account,
    ).order_by('-started_at').first()
    return render(request, 'arbitrage.html', {
        'nav_active': 'arbitrage',
        'accounts': accounts,
        'account': account,
        'default_exchanges': list(DEFAULT_ARB_EXCHANGES),
        'default_symbols': ', '.join(merged_syms),
        'cached_scan': cached_scan,
        'exchange_errors': exchange_errors,
        'arb_scans': scan_history,
        'arb_job': LabJobManager.serialize(job) if job is not None else None,
        'data_as_of': data_as_of,
        'freshness_warning': _freshness_warning(data_as_of),
    })


@login_required
@require_POST
def api_arbitrage_scan(request):
    from apps.strategies.lab_jobs import LabJobManager

    try:
        data = _parse_json_body(request)
    except (ValueError, RuntimeError) as exc:
        return _error(exc, 400)

    exchanges = data.get('exchanges')
    if exchanges is None:
        exchanges = list(DEFAULT_ARB_EXCHANGES)
    elif isinstance(exchanges, str):
        exchanges = [x.strip() for x in exchanges.split(',') if x.strip()]
    elif isinstance(exchanges, (list, tuple)):
        exchanges = [str(x).strip() for x in exchanges if str(x).strip()]
    else:
        return _error("Поле exchanges должно быть списком или строкой.", 400)

    raw_symbols = data.get('symbols')
    if raw_symbols is None:
        raw_symbols = list(DEFAULT_ARB_SYMBOLS)
    elif isinstance(raw_symbols, str):
        raw_symbols = [x.strip() for x in raw_symbols.split(',') if x.strip()]
    elif isinstance(raw_symbols, (list, tuple)):
        raw_symbols = [str(x).strip() for x in raw_symbols if str(x).strip()]
    else:
        return _error("Поле symbols должно быть списком или строкой.", 400)

    # Strict symbol validation: reject XSS payloads and malformed symbols (H-04).
    from apps.strategies.arbitrage import validate_arb_symbols
    try:
        raw_symbols = validate_arb_symbols(raw_symbols)
    except ValueError as exc:
        return _error(str(exc), 400)

    try:
        notional = float(data.get('notional_usd') if data.get('notional_usd') is not None else 1000.0)
    except (TypeError, ValueError):
        return _error("Поле notional_usd должно быть положительным конечным числом (до 10 000 000).", 400)
    if not math.isfinite(notional) or notional <= 0 or notional > 10_000_000:
        return _error("Поле notional_usd должно быть положительным конечным числом (до 10 000 000).", 400)

    _, account = _resolve_user_account(request.user, data.get('account_id'))
    # Sync scans block the HTTP worker for up to 8 exchanges x 7s timeouts;
    # keep this debug shortcut available to staff only.
    run_sync = bool(data.get('sync')) and request.user.is_staff
    job, reused = LabJobManager.enqueue_or_reuse(
        kind='arb_scan',
        account=account,
        params={
            'exchanges': exchanges[:8],
            'symbols': raw_symbols[:15],
            'notional_usd': notional,
        },
        user_id=request.user.id,
        run_sync=run_sync,
    )
    return JsonResponse({
        'ok': True,
        'reused': reused,
        'job_id': str(job.id),
        'job': LabJobManager.serialize(job),
    }, status=200 if (reused or run_sync) else 202)


# ---------------------------------------------------------------------------
# 3. Knowledge RAG (/knowledge/)
# ---------------------------------------------------------------------------

_TRACKED_FUNDAMENTAL_SERIES = (
    ('DCOILWTICO', 'Нефть WTI ($/барр.)'),
    ('DCOILBRENTEU', 'Нефть Brent ($/барр.)'),
    ('VIXCLS', 'Индекс страха VIX'),
    ('DTWEXBGS', 'Индекс доллара DXY'),
    ('DGS10', 'Доходность US 10Y (%)'),
    ('FEDFUNDS', 'Ставка ФРС (%)'),
    ('CPIAUCSL', 'Инфляция CPI (US)'),
    ('GPR_INDEX', 'Индекс геополитики GPR'),
    ('STABLECOIN_MCAP_USD', 'Кап. стейблкоинов ($)'),
    ('CRYPTO_FNG', 'Crypto Fear & Greed (alternative.me)'),
    ('CMC_FNG', 'Индекс страха и жадности CMC'),
)


_TOPIC_HUMAN = {
    'oil_energy': 'Нефть и энергетика',
    'armed_conflict': 'Военные конфликты',
    'sanctions_trade': 'Санкции и торговля',
}
_REGION_HUMAN = {
    'middle_east': 'Ближний Восток',
    'eastern_europe': 'Восточная Европа',
    'north_america': 'Северная Америка',
    'europe': 'Европа',
    'asia_pacific': 'Азия и Тихий океан',
    'latin_america': 'Латинская Америка',
    'africa': 'Африка',
    'global': 'Весь мир',
}
_MATCH_HUMAN = {
    'strict': 'Точное совпадение (макро, нефть и геополитика как сейчас)',
    'relaxed_macro_oil': 'Похожие макро-режим и ситуация с нефтью',
    'relaxed_macro_only': 'Похожий общий макро-режим',
    'insufficient': 'Похожих ситуаций в истории пока найдено мало',
}


_KNOWLEDGE_ANALOG_CACHE: dict[tuple, tuple[float, dict]] = {}
_KNOWLEDGE_ANALOG_TTL_SEC = 600.0


def clear_knowledge_analog_cache() -> None:
    """Сбросить кэш макро-аналогов после синхронизации фундаментальных данных."""
    _KNOWLEDGE_ANALOG_CACHE.clear()


def _cached_knowledge_analogs(symbol: str) -> dict:
    import time as _time
    from apps.decision.fundamentals import FundamentalRegimeService
    from apps.decision.macro_analogs import MacroAnalogService
    from apps.market_data.models import Candle

    sym = symbol or 'BTC/USDT:USDT'
    try:
        live_key = FundamentalRegimeService._live_cache_key(72)
        candle_cnt = Candle.objects.filter(timeframe='1d').count()
        cache_key = (sym, live_key, candle_cnt)
    except Exception:
        cache_key = None

    now_mono = _time.monotonic()
    if cache_key is not None:
        hit = _KNOWLEDGE_ANALOG_CACHE.get(cache_key)
        if hit and (now_mono - hit[0]) < _KNOWLEDGE_ANALOG_TTL_SEC:
            return hit[1]

    try:
        res = MacroAnalogService.find_similar_regimes(sym)
    except Exception:
        res = {'available': False, 'symbol': sym, 'match_level': 'insufficient', 'sample_size': 0}

    if cache_key is not None:
        if len(_KNOWLEDGE_ANALOG_CACHE) > 24:
            _KNOWLEDGE_ANALOG_CACHE.clear()
        _KNOWLEDGE_ANALOG_CACHE[cache_key] = (now_mono, res)
    return res


def _build_knowledge_fundamental_context(
    symbol: str = 'BTC/USDT:USDT',
    region: str = '',
    topic: str = '',
    min_severity: int = 1,
    days: int = 14,
) -> dict:
    from datetime import datetime, timedelta, timezone
    from apps.decision.fundamentals import (
        FundamentalRegimeService,
        describe_snapshot_human,
        explain_arbiter_impact,
    )
    from apps.decision.models import KnowledgeChunk
    from apps.market_data.models import GeopoliticalEvent, MacroSeriesPoint

    try:
        fundamentals = FundamentalRegimeService.get_snapshot()
    except Exception:
        fundamentals = {'available': False, 'is_fresh': False, 'macro_regime': 'UNKNOWN', 'stress_score': 0}

    analogs = _cached_knowledge_analogs(symbol or 'BTC/USDT:USDT')

    # Latest point per tracked series (10 indexed LIMIT 1 queries instead of full table scan)
    series_latest_map: dict[str, MacroSeriesPoint] = {}
    for code, _ in _TRACKED_FUNDAMENTAL_SERIES:
        latest_pt = (
            MacroSeriesPoint.objects.filter(series_code=code)
            .order_by('-observation_date')
            .first()
        )
        if latest_pt is not None:
            series_latest_map[code] = latest_pt

    series_trace = []
    for code, label in _TRACKED_FUNDAMENTAL_SERIES:
        pt = series_latest_map.get(code)
        if pt is None:
            series_trace.append({
                'code': code,
                'label': label,
                'value': None,
                'source': '—',
                'observation_date': None,
                'published_at': None,
            })
        else:
            val_num = float(pt.value)
            if code == 'STABLECOIN_MCAP_USD':
                val_display = f"${val_num / 1e9:,.2f}B"
            elif code == 'CRYPTO_FNG':
                val_display = f"{int(round(val_num))}/100"
            elif code in ('DCOILWTICO', 'DCOILBRENTEU'):
                val_display = f"${val_num:,.2f}"
            elif code in ('DGS10', 'FEDFUNDS'):
                val_display = f"{val_num:.2f}%"
            else:
                val_display = f"{val_num:,.2f}"
            series_trace.append({
                'code': code,
                'label': label,
                'value': val_num,
                'value_display': val_display,
                'source': pt.source,
                'observation_date': pt.observation_date.isoformat(),
                'published_at': pt.published_at.isoformat(),
            })

    since = datetime.now(timezone.utc) - timedelta(days=max(1, min(int(days or 14), 365)))
    ev_qs = GeopoliticalEvent.objects.filter(
        published_at__gte=since,
        severity__gte=max(1, min(int(min_severity or 1), 5)),
    )
    if region:
        ev_qs = ev_qs.filter(region=region)
    if topic:
        ev_qs = ev_qs.filter(topic=topic)

    geo_events = [
        {
            'id': ev.id,
            'source': ev.source,
            'event_date': ev.event_date.isoformat(),
            'published_at': ev.published_at.isoformat(),
            'region': ev.region,
            'region_label': _REGION_HUMAN.get(ev.region, ev.region),
            'topic': ev.topic,
            'topic_label': _TOPIC_HUMAN.get(ev.topic, ev.topic),
            'title': ev.title,
            'summary': ev.summary,
            'severity': int(ev.severity),
            'tone': ev.tone,
            'url': ev.url,
            'is_russian': _is_russian_title(ev.title),
        }
        for ev in ev_qs.order_by('-published_at')[:200]
    ]
    # Пользователь читает новости на русском: русскоязычные события идут первыми,
    # англоязычные остаются ниже как резерв, пока русских материалов мало.
    geo_events.sort(key=lambda item: not item['is_russian'])
    geo_events = geo_events[:40]

    all_regions = sorted({r for r in GeopoliticalEvent.objects.values_list('region', flat=True).distinct() if r})
    all_topics = sorted({t for t in GeopoliticalEvent.objects.values_list('topic', flat=True).distinct() if t})

    match_code = str(analogs.get('match_level') or 'insufficient')

    h7 = ((analogs.get('horizons') or {}).get(7)) or ((analogs.get('horizons') or {}).get('7')) or {}
    if analogs.get('available') and h7:
        wr = h7.get('win_rate_pct', 0)
        med = h7.get('median_return_pct', 0)
        mae = h7.get('median_mae_pct', 0)
        sign_med = f"+{med}%" if med > 0 else f"{med}%"
        analog_plain = (
            f"За последние годы нашлось {analogs.get('sample_size', 0)} похожих недель для {analogs.get('symbol', 'BTC')}. "
            f"Через 7 дней монета закрывалась в плюсе в {wr}% случаев, типичный итог {sign_med}, а средняя просадка внутри недели достигала {mae}%."
        )
    else:
        analog_plain = 'Для выбранной монеты пока не хватает истории свечей или макро-рядов, чтобы сравнить с прошлым.'

    human = {
        **describe_snapshot_human(fundamentals),
        'analog_match_title': _MATCH_HUMAN.get(match_code, match_code),
        'analog_plain': analog_plain,
    }

    return {
        'fundamentals': fundamentals,
        'analogs': analogs,
        'arbiter_explain': explain_arbiter_impact(fundamentals),
        'human': human,
        'series_trace': series_trace,
        'geo_events': geo_events,
        'geo_total_count': GeopoliticalEvent.objects.count(),
        'rag_chunks_count': KnowledgeChunk.objects.count(),
        'geo_regions': [{'code': r, 'label': _REGION_HUMAN.get(r, r)} for r in all_regions],
        'geo_topics': [{'code': t, 'label': _TOPIC_HUMAN.get(t, t)} for t in all_topics],
    }


@login_required
def knowledge_view(request):
    accounts, account = _resolve_user_account(request.user, request.GET.get('account_id'))
    pairs = _ensure_default_pairs(account)
    bases = list(pairs.values_list('base_asset', flat=True))
    initial = KnowledgeRAGService.search('', limit=15, user=request.user)
    sources = KnowledgeSourcesService.list_sources()
    intel = InfluencerContextService.get_multi_source_context(
        limit=80, watchlist_bases=bases or None, user=request.user,
    )
    pair_symbols = list(pairs.values_list('symbol', flat=True))
    analog_symbols = list(dict.fromkeys([*pair_symbols, 'BTC/USDT:USDT', 'ETH/USDT:USDT', 'SOL/USDT:USDT']))[:12]
    default_symbol = next((s for s in analog_symbols if s.startswith('BTC/')), analog_symbols[0] if analog_symbols else 'BTC/USDT:USDT')
    from apps.decision.event_extractor import LLMExtractorClient
    from apps.decision.models import AssetClaim

    fund_ctx = _build_knowledge_fundamental_context(symbol=default_symbol)
    extractor_status = LLMExtractorClient.status_summary()

    claim_bases = list(AssetClaim.objects.values_list('asset', flat=True).distinct())
    priority = ['BTC', 'ETH', 'SOL', 'XRP', 'BNB', 'DOGE', 'ADA', 'TON', 'AVAX', 'LINK']
    merged_assets = {str(b).upper() for b in (*bases, *claim_bases) if b and str(b).upper() != 'GLOBAL'}
    intel_assets = [a for a in priority if a in merged_assets] + sorted(merged_assets - set(priority))
    if not intel_assets:
        intel_assets = ['BTC', 'ETH', 'SOL']

    return render(request, 'knowledge.html', {
        'nav_active': 'knowledge',
        'accounts': accounts,
        'account': account,
        'initial': initial,
        'sources': sources,
        'intel': intel,
        'fund': fund_ctx,
        'analog_symbols': analog_symbols,
        'default_analog_symbol': default_symbol,
        'fund_json': json.dumps(fund_ctx, ensure_ascii=False),
        'extractor_status': extractor_status,
        'intel_assets': intel_assets,
    })


@login_required
def api_knowledge_fundamentals(request):
    if request.method == 'GET':
        symbol = str(request.GET.get('symbol') or 'BTC/USDT:USDT').strip()
        region = str(request.GET.get('region') or '').strip()
        topic = str(request.GET.get('topic') or '').strip()
        try:
            min_sev = int(request.GET.get('min_severity') or 1)
        except (TypeError, ValueError):
            min_sev = 1
        try:
            days = int(request.GET.get('days') or 14)
        except (TypeError, ValueError):
            days = 14
        ctx = _build_knowledge_fundamental_context(
            symbol=symbol, region=region, topic=topic, min_severity=min_sev, days=days,
        )
        return JsonResponse({'ok': True, **ctx})

    if request.method != 'POST':
        return _error("Метод не поддерживается.", 405)
    if not request.user.is_staff:
        return _error(
            "Синхронизация глобальных фундаментальных источников доступна только администратору (staff).",
            403,
        )

    try:
        data = _parse_json_body(request)
    except (ValueError, RuntimeError) as exc:
        return _error(exc, 400)

    action = str(data.get('action') or 'sync').strip().lower()
    if action != 'sync':
        return _error(f"Неизвестное действие: {action}", 400)

    from apps.decision.pipeline import KnowledgeJobManager

    run_async = bool(data.get('background')) or (data.get('sync') is False)
    job, reused = KnowledgeJobManager.enqueue_or_reuse(
        kind='fundamentals',
        user_id=request.user.id,
        sync=not run_async,
    )
    job_data = KnowledgeJobManager.serialize_job(job)
    if run_async:
        return JsonResponse({
            'ok': True,
            'reused': reused,
            'job_id': str(job.id),
            'job': job_data,
        }, status=200 if reused else 202)

    if job.status == 'FAILED':
        return _error(job.error_text or "Ошибка обновления фундаментальных данных.", 500)

    summary = job_data.get('summary') or {}
    sync_payload = summary.get('sync') or {'total_count': 0, 'errors': {}}
    rag_res = summary.get('rag_index') or {}
    symbol = str(data.get('symbol') or 'BTC/USDT:USDT').strip()
    ctx = _build_knowledge_fundamental_context(symbol=symbol)
    return JsonResponse({
        'ok': True,
        'job_id': str(job.id),
        'job': job_data,
        'sync': sync_payload,
        'rag_index': rag_res,
        **ctx,
    })


@login_required
@require_GET
def api_knowledge_search(request):
    query = str(request.GET.get('q') or '')
    source = str(request.GET.get('source') or '').strip() or None
    category = str(request.GET.get('category') or '').strip() or None
    try:
        limit = max(1, min(int(request.GET.get('limit') or 15), 40))
    except (TypeError, ValueError):
        limit = 15
    return JsonResponse({
        'ok': True,
        **KnowledgeRAGService.search(
            query, limit=limit, source=source, category=category,
            user=request.user,
        ),
    })


@login_required
@require_POST
def api_knowledge_upload(request):
    uploaded = request.FILES.get('file')
    if not uploaded:
        return _error("Прикрепите файл (.txt, .md или .vtt).", 400)
    if getattr(uploaded, 'size', 0) > 5 * 1024 * 1024:
        return _error("Файл превышает допустимый размер (5 МБ).", 400)
    try:
        saved = KnowledgeRAGService.upload_text_document(uploaded.name, uploaded.read())
    except (ValueError, RuntimeError) as exc:
        return _error(exc, 400)
    return JsonResponse({'ok': True, 'file': saved})


@login_required
@require_POST
def api_knowledge_note(request):
    try:
        data = _parse_json_body(request)
    except (ValueError, RuntimeError) as exc:
        return _error(exc, 400)

    action = str(data.get('action') or 'add').strip().lower()
    if action == 'delete':
        ok = KnowledgeRAGService.delete_note(str(data.get('note_id') or ''), user=request.user)
        if not ok:
            return _error("Заметка не найдена или принадлежит другому пользователю.", 404)
        return JsonResponse({'ok': True})

    try:
        note = KnowledgeRAGService.add_note(
            title=data.get('title', ''),
            body=data.get('body', ''),
            category=data.get('category', 'macro'),
            tags=data.get('tags', ''),
            user_id=request.user.id,
        )
    except (ValueError, RuntimeError) as exc:
        return _error(exc, 400)
    return JsonResponse({'ok': True, 'note': note})


@login_required
def api_knowledge_sources(request):
    if request.method == 'GET':
        return JsonResponse({'ok': True, 'sources': KnowledgeSourcesService.list_sources()})
    if request.method != 'POST':
        return _error("Метод не поддерживается.", 405)
    if not request.user.is_staff:
        return _error(
            "Изменение глобальных источников знаний доступно только администратору (staff).",
            403,
        )

    try:
        data = _parse_json_body(request)
    except (ValueError, RuntimeError) as exc:
        return _error(exc, 400)

    action = str(data.get('action') or 'list').strip().lower()
    if action == 'add':
        try:
            src = KnowledgeSourcesService.add_source(
                kind=data.get('kind', ''),
                name=data.get('name', ''),
                url=data.get('url', ''),
            )
            return JsonResponse({'ok': True, 'source': src, 'sources': KnowledgeSourcesService.list_sources()})
        except ValueError as exc:
            return _error(exc, 400)

    if action == 'remove':
        ok = KnowledgeSourcesService.remove_source(str(data.get('source_id') or ''))
        if not ok:
            return _error("Источник не найден.", 404)
        return JsonResponse({'ok': True, 'sources': KnowledgeSourcesService.list_sources()})

    if action in ('sync_one', 'sync_rss', 'sync_youtube', 'sync_all', 'backfill_youtube', 'reextract_llm'):
        from apps.decision.pipeline import KnowledgeJobManager

        kind_map = {
            'sync_rss': 'rss',
            'sync_youtube': 'youtube',
            'sync_all': 'all',
            'backfill_youtube': 'youtube_backfill',
            'reextract_llm': 'extract_llm',
        }
        src_id = str(data.get('source_id') or '').strip() if action == 'sync_one' else str(data.get('source_id') or '').strip()
        if action == 'sync_one':
            if not src_id:
                return _error("Укажите source_id.", 400)
            sources = KnowledgeSourcesService.list_sources()
            src_obj = next((s for s in sources if s.get('id') == src_id), None)
            if not src_obj:
                return _error(f"Источник '{src_id}' не найден.", 404)
            job_kind = 'youtube' if src_obj.get('kind') == 'youtube' else 'rss'
        else:
            job_kind = kind_map[action]

        if action == 'reextract_llm':
            from apps.decision.event_extractor import LLMExtractorClient
            cfg = LLMExtractorClient.resolve_runtime_config(force_llm=True)
            if not cfg.get('enabled'):
                return _error(
                    "LLM-провайдер не настроен. В настройках Советника выберите "
                    "OpenAI-compat / Gemini / Anthropic / OpenCode CLI / Hermes CLI / Antigravity CLI (agy).",
                    400,
                )

        run_sync = bool(data.get('sync'))
        days_arg = safe_int(data.get('days'))
        limit_arg = safe_int(data.get('limit'))
        batch_arg = safe_int(data.get('batch_size')) or 30

        keys_raw = data.get('event_keys') or []
        if isinstance(keys_raw, str):
            keys_raw = [keys_raw]
        event_keys = [str(k).strip() for k in keys_raw if str(k).strip()]

        vids_raw = data.get('video_ids') or []
        if isinstance(vids_raw, str):
            vids_raw = [vids_raw]
        video_ids = [str(v).strip() for v in vids_raw if str(v).strip()]

        job, reused = KnowledgeJobManager.enqueue_or_reuse(
            kind=job_kind,
            source_id=src_id,
            user_id=request.user.id,
            sync=run_sync,
            days=days_arg,
            limit=limit_arg,
            batch_size=batch_arg,
            event_keys=event_keys or None,
            video_ids=video_ids or None,
        )
        job_data = KnowledgeJobManager.serialize_job(job)
        status_code = 200 if (reused or run_sync) else 202
        return JsonResponse({
            'ok': True,
            'reused': reused,
            'job_id': str(job.id),
            'job': job_data,
            'synced': (job_data.get('summary') or {}).get('synced', []),
            'errors': (job_data.get('summary') or {}).get('errors', []),
        }, status=status_code)

    return _error(f"Неизвестное действие: {action}", 400)


@login_required
@require_GET
def api_knowledge_jobs(request):
    from apps.decision.event_extractor import LLMExtractorClient
    from apps.decision.models import KnowledgeSyncJob
    from apps.decision.pipeline import KnowledgeJobManager

    job_id = str(request.GET.get('job_id') or '').strip()
    # GET не должен мутировать БД: reap_stale() убран из этого обработчика.
    # Чистка брошенных задач происходит только при enqueue_or_reuse.
    if job_id:
        qs = KnowledgeSyncJob.objects.filter(id=job_id)
        if not request.user.is_staff:
            # Non-staff видит только свои задачи; NULL-owner невидим.
            qs = qs.filter(created_by_id=request.user.id)
        job = qs.first()
        if job is None:
            return _error("Задача не найдена.", 404)
        return JsonResponse({
            'ok': True,
            'job': KnowledgeJobManager.serialize_job(job),
            'extractor': LLMExtractorClient.status_summary(),
        })
    list_kwargs = {'limit': 5}
    if not request.user.is_staff:
        list_kwargs['user_id'] = request.user.id
    return JsonResponse({
        'ok': True,
        'jobs': KnowledgeJobManager.list_recent(**list_kwargs),
        'extractor': LLMExtractorClient.status_summary(),
    })


@login_required
@require_GET
def api_knowledge_events(request):
    """Список событий для ручного выбора объёма LLM-переразбора."""
    from django.db.models import Count

    from apps.decision.models import TimelineEvent

    kind = str(request.GET.get('kind') or '').strip().lower()
    source_id = str(request.GET.get('source_id') or '').strip()
    query = str(request.GET.get('q') or '').strip()
    mode = str(request.GET.get('mode') or '').strip().lower()
    days = safe_int(request.GET.get('days'))
    limit = min(max(safe_int(request.GET.get('limit')) or 50, 1), 500)
    offset = max(safe_int(request.GET.get('offset')) or 0, 0)

    qs = TimelineEvent.objects.all()
    if kind in ('youtube', 'rss'):
        qs = qs.filter(source_kind=kind)
    if source_id:
        qs = qs.filter(source_id=source_id)
    if query:
        qs = qs.filter(title__icontains=query)
    if mode in ('rules', 'llm'):
        qs = qs.filter(extractor_mode=mode)
    if days and days > 0:
        qs = qs.filter(published_at__gte=timezone.now() - timedelta(days=days))

    total = qs.count()
    rows = list(qs.order_by('-published_at')[offset:offset + limit])

    sources = list(
        TimelineEvent.objects.filter(source_kind__in=('youtube', 'rss'))
        .values('source_kind', 'source_id')
        .annotate(count=Count('id'))
        .order_by('-count')[:100]
    )

    events = [
        {
            'external_key': ev.external_key,
            'title': ev.title,
            'source_kind': ev.source_kind,
            'source_id': ev.source_id,
            'published_at': ev.published_at.isoformat() if ev.published_at else '',
            'extractor_mode': ev.extractor_mode,
            'importance': ev.importance,
            'sentiment': ev.sentiment,
            'url': ev.url,
            'summary': (ev.summary or '')[:280],
        }
        for ev in rows
    ]
    return JsonResponse({
        'ok': True,
        'total': total,
        'offset': offset,
        'limit': limit,
        'events': events,
        'sources': [
            {
                'kind': s['source_kind'],
                'source_id': s['source_id'],
                'count': s['count'],
            }
            for s in sources
        ],
    })


@login_required
@require_GET
def api_knowledge_youtube_preview(request):
    """Что будет скачано с канала YouTube — список до старта загрузки."""
    source_id = str(request.GET.get('source_id') or '').strip()
    if not source_id:
        return _error("Укажите source_id.", 400)
    limit = safe_int(request.GET.get('limit')) or 25
    days = safe_int(request.GET.get('days')) or 90
    try:
        payload = KnowledgeSourcesService.preview_youtube_source(
            source_id, limit=limit, days=days,
        )
    except ValueError as exc:
        return _error(exc, 404)
    except RuntimeError as exc:
        return _error(exc, 502)
    return JsonResponse({'ok': True, **payload})


@login_required
@require_GET
def api_knowledge_youtube_files(request):
    """Локально сохранённые субтитры источника (для управления записями)."""
    source_id = str(request.GET.get('source_id') or '').strip()
    if not source_id:
        return _error("Укажите source_id.", 400)
    try:
        payload = KnowledgeSourcesService.list_youtube_files(source_id)
    except ValueError as exc:
        return _error(exc, 404)
    return JsonResponse({'ok': True, **payload})


@login_required
@require_POST
def api_knowledge_youtube_delete(request):
    """Удаление файлов субтитров выбранных видео (события в базе не трогаем)."""
    if not request.user.is_staff:
        return _error("Удаление субтитров доступно только администратору (staff).", 403)
    try:
        data = _parse_json_body(request)
    except (ValueError, RuntimeError) as exc:
        return _error(exc, 400)

    source_id = str(data.get('source_id') or '').strip()
    if not source_id:
        return _error("Укажите source_id.", 400)
    video_ids = data.get('video_ids') or []
    if isinstance(video_ids, str):
        video_ids = [video_ids]
    try:
        payload = KnowledgeSourcesService.delete_youtube_files(source_id, list(video_ids))
    except ValueError as exc:
        return _error(exc, 400)
    return JsonResponse({'ok': True, **payload})


@login_required
@require_GET
def api_knowledge_timeline(request):
    from apps.decision.timeline_api import build_timeline_payload

    gran = str(request.GET.get('granularity') or 'month').strip().lower()
    year_v = safe_int(request.GET.get('year'))
    month_v = safe_int(request.GET.get('month'))
    day_v = safe_int(request.GET.get('day'))
    similar_v = safe_int(request.GET.get('similar_to_cluster_id'))
    limit_v = safe_int(request.GET.get('limit')) or 40

    payload = build_timeline_payload(
        granularity=gran,
        year=year_v,
        month=month_v,
        day=day_v,
        asset=str(request.GET.get('asset') or '').strip(),
        source_id=str(request.GET.get('source_id') or '').strip(),
        topic=str(request.GET.get('topic') or '').strip(),
        sentiment=str(request.GET.get('sentiment') or '').strip(),
        as_of=request.GET.get('as_of'),
        similar_to_cluster_id=similar_v,
        limit=limit_v,
    )
    return JsonResponse({'ok': True, **payload})


@login_required
@require_GET
def api_knowledge_intelligence(request):
    from apps.decision.timeline_api import build_intelligence_payload

    asset = str(request.GET.get('asset') or 'BTC').strip().upper()
    as_of = request.GET.get('as_of')
    payload = build_intelligence_payload(asset=asset, as_of=as_of)
    return JsonResponse({'ok': True, **payload})


# ---------------------------------------------------------------------------
# 4. MCP Agents Hub (/agents/)
# ---------------------------------------------------------------------------

@login_required
def agents_view(request):
    from scripts.nautilus_mcp import TOOLS

    accounts, account = _resolve_user_account(request.user, request.GET.get('account_id'))
    mcp_config = json.dumps({
        'mcpServers': {
            'nautilus': {
                'command': 'uv',
                'args': ['run', 'python', 'scripts/nautilus_mcp.py', '--user', request.user.username],
            }
        }
    }, ensure_ascii=False, indent=2)
    return render(request, 'agents.html', {
        'nav_active': 'agents',
        'accounts': accounts,
        'account': account,
        'tools': TOOLS,
        'mcp_config': mcp_config,
    })


# Read-only tool allowlist for the browser MCP test endpoint. Non-staff users
# may only invoke tools in this set through api_agents_mcp_test. Tools that
# create state (watchlist/account creation), call LLM providers (advisor, RAG),
# hit external networks (arbitrage/CCXT), or move funds (open_trade) are excluded.
MCP_BROWSER_READONLY_ALLOWLIST = frozenset({
    'nautilus_get_chart_indicators',
    'nautilus_get_positions_signals',
    'nautilus_get_geopolitical_events',
})


@login_required
@require_POST
def api_agents_mcp_test(request):
    from scripts.nautilus_mcp import call_tool

    try:
        data = _parse_json_body(request)
    except (ValueError, RuntimeError) as exc:
        return _error(exc, 400)

    tool_name = str(data.get('tool') or '').strip()
    # Strict JSON-object validation: explicit falsy non-object values ([], "", 0,
    # False, null) must be rejected with 400, not silently coerced to {}.
    # Only a missing 'arguments' key may default to {}.
    if 'arguments' not in data:
        args = {}
    else:
        args = data['arguments']
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception as exc:
                return _error(f"Некорректный JSON аргументов: {exc}", 400)
        if not isinstance(args, dict):
            return _error("Аргументы должны быть JSON-объектом.", 400)

    # nautilus_open_trade moves funds — blocked for every user including staff,
    # because this browser endpoint is read-only.
    if tool_name == 'nautilus_open_trade':
        return _error("Тестовый вызов в браузере ограничен read-only инструментами.", 400)

    # Non-staff can only invoke explicitly read-only tools. Unknown tool names
    # fall through to this check and are rejected with 403 as well.
    if not request.user.is_staff and tool_name not in MCP_BROWSER_READONLY_ALLOWLIST:
        return _error("Инструмент недоступен в read-only браузерном режиме.", 403)

    # Read-only guard: nautilus_get_chart_indicators and nautilus_get_positions_signals
    # go through _resolve_user_account/_ensure_default_pairs inside call_tool, which
    # auto-create ExchangeAccount/TradingPair rows when none exist. Verify the state
    # already exists using read-only queries before invoking call_tool so that no
    # writes occur through this browser endpoint.
    if tool_name in ('nautilus_get_chart_indicators', 'nautilus_get_positions_signals'):
        from apps.exchanges.models import TradingPair

        user_accounts = ExchangeAccount.objects.filter(user=request.user).order_by('id')
        if not user_accounts.exists():
            return _error(
                "Счёт не найден. Read-only браузерный режим не создаёт счета.",
                404,
            )
        raw_account_id = args.get('account_id')
        if raw_account_id is not None:
            account = user_accounts.filter(id=raw_account_id).first()
        else:
            account = user_accounts.first()
        if account is None:
            return _error("Счёт не найден.", 404)
        if not TradingPair.objects.filter(exchange=account).exists():
            return _error(
                "Торговые пары не настроены. Read-only браузерный режим не создаёт пары.",
                404,
            )

    try:
        result = call_tool(tool_name, args, username=request.user.username)
    except Exception as exc:
        return _error(exc, 400)
    return JsonResponse({'ok': True, 'result': result})


# ---------------------------------------------------------------------------
# 5. In-App Background Services Control (no CLI needed)
# ---------------------------------------------------------------------------

@login_required
def api_system_services(request):
    if request.method == 'GET':
        services = RuntimeServiceManager.status()
        hb = SystemHeartbeat.objects.filter(name='market_data_scheduler').first()
        hb_source = ((hb.details or {}).get('source') or 'none') if hb else 'none'

        user_accounts = ExchangeAccount.objects.filter(user=request.user).order_by('id')
        raw_account_id = safe_int(request.GET.get('account_id'))
        if raw_account_id is not None:
            acc = user_accounts.filter(id=raw_account_id).first()
            if acc is None:
                acc = user_accounts.filter(is_active=True).first() or user_accounts.first()
        else:
            acc = user_accounts.filter(is_active=True).first() or user_accounts.first()

        snapshots_age_minutes = None
        snapshots_stale = False
        if acc is not None:
            from apps.strategies.snapshots import RadarSnapshotService

            snapshots_age_minutes, snapshots_stale = RadarSnapshotService.account_freshness(acc)

        if hb:
            age_minutes = max(0.0, (timezone.now() - hb.last_seen).total_seconds() / 60.0)
            heartbeat = {
                'last_seen': hb.last_seen.isoformat(),
                'age_minutes': round(age_minutes, 1),
                'authoritative': RuntimeServiceManager.external_scheduler_active(),
                'source': hb_source,
                'snapshots_age_minutes': snapshots_age_minutes,
                'snapshots_stale': snapshots_stale,
            }
        else:
            heartbeat = {
                'last_seen': None,
                'age_minutes': None,
                'authoritative': False,
                'source': 'none',
                'snapshots_age_minutes': snapshots_age_minutes,
                'snapshots_stale': snapshots_stale,
            }
        services['scheduler_heartbeat'] = heartbeat

        # Статус планировщика считаем по heartbeat: воркер почти всегда живёт
        # отдельным процессом, и флаг в памяти веб-сервера для него всегда
        # false. Без этой правки страница писала «Остановлен» при живом цикле.
        activity = RuntimeServiceManager.scheduler_activity()
        scheduler = services.get('scheduler') or {}
        scheduler['active'] = activity['active']
        scheduler['heartbeat_fresh'] = activity['heartbeat_fresh']
        scheduler['process_alive'] = activity['process_alive']
        if activity['heartbeat_fresh'] and not scheduler.get('running'):
            scheduler['last_status'] = 'Работает (подтверждено heartbeat)'
            scheduler['last_run'] = heartbeat['last_seen']
        elif not activity['process_alive']:
            # Метка свежая, но процесса нет: воркер остановлен или упал.
            scheduler['last_status'] = 'Остановлен (процесс не найден)'
        heartbeat['fresh'] = activity['heartbeat_fresh']
        heartbeat['process_alive'] = activity['process_alive']
        from apps.core.scheduler_observability import scheduler_state_payload

        effective_payload = scheduler_state_payload(legacy_activity=activity)
        scheduler.update(effective_payload)
        heartbeat.update({
            'state': effective_payload['state'],
            'reason_code': effective_payload['reason_code'],
            'heartbeat_state': effective_payload['heartbeat_state'],
            'heartbeat_age_seconds': effective_payload['heartbeat_age_seconds'],
            'enrollment_complete': effective_payload['enrollment_complete'],
            'lease_domain_id': effective_payload['lease_domain_id'],
        })
        services['scheduler'] = scheduler
        return JsonResponse({'ok': True, 'services': services})
    if request.method != 'POST':
        return _error("Метод не поддерживается.", 405)
    if not request.user.is_staff:
        return _error(
            "Управление глобальными фоновыми службами доступно только администратору (staff).",
            403,
        )

    try:
        data = _parse_json_body(request)
    except (ValueError, RuntimeError) as exc:
        return _error(exc, 400)

    service = str(data.get('service') or '').strip().lower()
    action = str(data.get('action') or '').strip().lower()

    try:
        if service == 'scheduler' and action in ('start_worker', 'stop_worker'):
            from apps.core.scheduler_worker import (
                SchedulerWorkerError,
                spawn_worker,
                stop_worker,
            )

            try:
                if action == 'start_worker':
                    launched = spawn_worker()
                    return JsonResponse({
                        'ok': True,
                        'pid': launched['pid'],
                        'status': launched['status'],
                    })
                manual = bool(
                    data.get('manual_confirmed') or data.get('confirm_stale')
                )
                stopped = stop_worker(manual_confirmed=manual)
                return JsonResponse({
                    'ok': True, 'stopped': True, 'pid': stopped['pid'],
                })
            except SchedulerWorkerError as exc:
                message = str(exc)
                if message == 'already active':
                    message = 'Воркер уже запущен или запускается; повторный запуск заблокирован.'
                return _error(message, 409)
        if service in ('scheduler', 'arbitrage_rss', 'fundamentals'):
            if action == 'start':
                if service == 'scheduler' and RuntimeServiceManager.external_scheduler_active():
                    return _error(
                        "Планировщик уже работает внешним процессом; повторный запуск заблокирован.",
                        409,
                    )
                try:
                    RuntimeServiceManager.start_loop(service, interval_min=data.get('interval_min'))
                except Exception as exc:
                    from scheduler_safety.guard import StartRejected

                    if isinstance(exc, StartRejected):
                        return _error(str(exc), 409)
                    raise
            elif action == 'stop':
                RuntimeServiceManager.stop_loop(service)
            else:
                return _error("Для фоновой службы используйте action='start' или 'stop'.", 400)
        elif service == 'sync_history':
            symbols = data.get('symbols') or []
            if not isinstance(symbols, list):
                symbols = [symbols]
            days_val = safe_int(data.get('days') if data.get('days') not in (None, '') else 365)
            if days_val is None:
                return _error("Поле days должно быть целым числом.", 400)
            RuntimeServiceManager.start_history_sync(
                days=days_val,
                timeframe=str(data.get('timeframe') or '4h'),
                symbols=[str(s) for s in symbols if s],
            )
        elif service == 'telegram_advisor':
            if action == 'start':
                RuntimeServiceManager.start_telegram_advisor(username=request.user.username)
            elif action == 'stop':
                RuntimeServiceManager.stop_telegram_advisor()
            else:
                return _error("Для telegram_advisor используйте action='start' или 'stop'.", 400)
        else:
            return _error(f"Неизвестная служба: {service}", 400)
    except (ValueError, RuntimeError) as exc:
        return _error(exc, 400)

    return JsonResponse({'ok': True, 'services': RuntimeServiceManager.status()})


# ---------------------------------------------------------------------------
# 6. Strategy Studio (Visual Rule & Ensemble Builder + Instant Backtest)
# ---------------------------------------------------------------------------

@login_required
def strategies_studio_view(request):
    from apps.exchanges.models import TradingPair
    accounts, account = _resolve_user_account(request.user, request.GET.get('account_id'))
    pairs = _ensure_default_pairs(account)
    if not pairs.exists():
        all_p = TradingPair.objects.filter(exchange=account).order_by('symbol')
        clean_ids = [p.id for p in all_p if '-' not in p.symbol and p.symbol.count('/') == 1]
        pairs = all_p.filter(id__in=clean_ids) if clean_ids else all_p
    strategies = StrategyStudioService.list_strategies()
    global_settings = SystemGlobalSettings.get_settings()
    # Бейдж в Studio должен отражать реальный режим терминала, а не флаг s.active:
    # флаг может быть устаревшим (например, active=True при глобальном режиме AUTO).
    mode = str(global_settings.strategy_mode or '').strip().upper()
    badge_label = ''
    active_mode_hint = ''
    if mode == 'ALL':
        effective_active_ids = [
            s['id'] for s in strategies if s.get('id') in ALL_MODE_PRESET_IDS
        ]
        badge_label = 'В НАБОРЕ ALL' if effective_active_ids else ''
        active_mode_hint = (
            'Режим ALL: LIVE разрешён, только если у всех 6 стратегий есть '
            'свежий walk-forward fw-v1 с положительным OOS.'
        )
    elif mode == 'STUDIO_ACTIVE':
        # Терминал использует только первую активную конфигурацию.
        active_strategy = StrategyStudioService.get_active_strategy() or {}
        active_id = str(active_strategy.get('id') or '')
        effective_active_ids = [active_id] if active_id else []
        badge_label = 'АКТИВНА В ТЕРМИНАЛЕ' if active_id else ''
    elif mode == 'AUTO':
        effective_active_ids = []
        active_mode_hint = 'Режим AUTO: стратегии выбираются динамически по funding/ADX.'
    elif mode == 'FUNDING_SQUEEZE':
        effective_active_ids = []
        active_mode_hint = (
            'Режим FUNDING_SQUEEZE: используется фиксированная стратегия по funding/OI.'
        )
    elif mode == 'CARRY_ONLY':
        effective_active_ids = []
        active_mode_hint = 'Режим CARRY_ONLY: направленные входы отключены.'
    else:
        target_id = STRATEGY_MODE_TO_BUILTIN.get(mode)
        effective_active_ids = [target_id] if target_id else []
        badge_label = 'АКТИВНА В ТЕРМИНАЛЕ' if target_id else ''
    requested_symbol = str(request.GET.get('symbol') or '').strip()
    studio_pair = (
        pairs.filter(symbol=requested_symbol).first() if requested_symbol else pairs.first()
    )
    data_as_of = None
    if studio_pair is not None:
        last_candle_ts = (
            Candle.objects.filter(
                pair=studio_pair,
                timeframe='4h',
                timestamp__lte=closed_candle_cutoff('4h'),
            )
            .order_by('-timestamp')
            .values_list('timestamp', flat=True)
            .first()
        )
        data_as_of = _as_of_iso(last_candle_ts)
    return render(request, 'strategies_studio.html', {
        'nav_active': 'strategies',
        'accounts': accounts,
        'account': account,
        'pairs': pairs,
        'global_settings': global_settings,
        'strategies_json': json.dumps(strategies, ensure_ascii=False),
        'effective_active_ids': json.dumps(effective_active_ids, ensure_ascii=False),
        'active_mode': mode,
        'active_mode_hint': active_mode_hint,
        'badge_label_json': json.dumps(badge_label, ensure_ascii=False),
        'data_as_of': data_as_of,
        'freshness_warning': _freshness_warning(data_as_of),
    })


@login_required
def api_studio_strategies(request):
    if request.method == 'GET':
        gs = SystemGlobalSettings.get_settings()
        return JsonResponse({
            'ok': True,
            'strategy_mode': gs.strategy_mode,
            'strategies': StrategyStudioService.list_strategies(),
        })
    if request.method != 'POST':
        return _error("Метод не поддерживается.", 405)
    if not request.user.is_staff:
        return _error(
            "Изменение глобальных стратегий Studio доступно только администратору (staff).",
            403,
        )

    try:
        data = _parse_json_body(request)
    except (ValueError, RuntimeError) as exc:
        return _error(exc, 400)

    action = str(data.get('action') or 'save').strip().lower()
    try:
        if action == 'save':
            payload = data.get('strategy') if 'strategy' in data else data
            saved = StrategyStudioService.save_strategy(payload)
            return JsonResponse({'ok': True, 'strategy': saved, 'strategies': StrategyStudioService.list_strategies()})
        if action == 'delete':
            ok = StrategyStudioService.delete_strategy(str(data.get('id') or ''))
            if not ok:
                return _error("Нельзя удалить встроенный пресет или стратегия не найдена.", 400)
            return JsonResponse({'ok': True, 'strategies': StrategyStudioService.list_strategies()})
        if action == 'activate':
            active, target_mode = StrategyStudioService.activate_and_sync(str(data.get('id') or ''))
            return JsonResponse({
                'ok': True,
                'strategy': active,
                'strategy_mode': target_mode,
                'strategies': StrategyStudioService.list_strategies(),
            })
        if action == 'walk_forward':
            from apps.exchanges.models import TradingPair
            from apps.strategies.lab_jobs import LabJobManager
            from apps.strategies.studio import config_hash as studio_config_hash

            symbol = str(data.get('symbol') or '').strip()
            if not symbol:
                return _error("Укажите символ для walk-forward.", 400)
            strategy_id = str(data.get('id') or '').strip()
            if not strategy_id:
                strategy_id = str((StrategyStudioService.get_active_strategy() or {}).get('id') or '')
            target = next(
                (s for s in StrategyStudioService.list_strategies()
                 if str(s.get('id') or '') == strategy_id),
                None,
            )
            if target is None:
                return _error("Стратегия Studio не найдена.", 404)
            _, account = _resolve_user_account(request.user, data.get('account_id'))
            base_params = {
                'strategy': 'studio_rules',
                'config_id': strategy_id,
                'config_hash': studio_config_hash(target),
                # Без таймфрейма воркер молча берёт 1h и результат LIVE-допуска
                # не соответствует рецепту стратегии.
                'timeframe': str(target.get('timeframe') or '4h'),
            }
            if symbol == '__all__':
                # Одна задача на пару: воркер walk-forward ожидает одну пару.
                targets = list(_ensure_default_pairs(account).order_by('symbol')[:50])
                job_ids: list[str] = []
                reused_any = False
                first_job = None
                for target_pair in targets:
                    params = dict(base_params, symbol=target_pair.symbol)
                    job, reused = LabJobManager.enqueue_or_reuse(
                        kind='research_wf', account=account, pair=target_pair,
                        params=params, user_id=request.user.id,
                    )
                    job_ids.append(str(job.id))
                    reused_any = reused_any or reused
                    if first_job is None:
                        first_job = job
                return JsonResponse({
                    'ok': True,
                    'all_pairs': True,
                    'reused': reused_any,
                    'job_id': str(first_job.id) if first_job else '',
                    'jobs': job_ids,
                    'job': LabJobManager.serialize(first_job) if first_job else None,
                })
            pair = TradingPair.objects.filter(exchange=account, symbol=symbol).first()
            params = dict(base_params, symbol=symbol)
            job, reused = LabJobManager.enqueue_or_reuse(
                kind='research_wf', account=account, pair=pair, params=params,
                user_id=request.user.id,
            )
            return JsonResponse({
                'ok': True,
                'reused': reused,
                'job_id': str(job.id),
                'job': LabJobManager.serialize(job),
            }, status=200 if reused else 202)
    except (ValueError, TypeError) as exc:
        return _error(exc, 400)
    return _error(f"Неизвестное действие: {action}", 400)


@login_required
@require_POST
def api_studio_run(request):
    from apps.exchanges.models import TradingPair
    try:
        data = _parse_json_body(request)
    except (ValueError, RuntimeError) as exc:
        return _error(exc, 400)
    from apps.core.spa_shell import check_mutation_gate
    gate_resp = check_mutation_gate(request, "studio_run", payload=data)
    if gate_resp is not None:
        return gate_resp

    _, account = _resolve_user_account(request.user, data.get('account_id'))
    pairs = _ensure_default_pairs(account)
    all_pairs = TradingPair.objects.filter(exchange=account).order_by('symbol')
    symbol = str(data.get('symbol') or '').strip()
    pair = (
        (pairs.filter(symbol=symbol).first() or all_pairs.filter(symbol=symbol).first())
        if symbol else (pairs.first() or all_pairs.first())
    )
    if pair is None and symbol != '__all__':
        return _error("Добавьте хотя бы одну пару в Терминале для проверки стратегии.", 400)

    cfg = data.get('strategy') or {}
    if not isinstance(cfg, dict):
        return _error("Параметр strategy должен быть JSON-объектом.", 400)
    settings = SystemGlobalSettings.get_settings()
    if symbol == '__all__':
        rows = []
        for target in list(pairs.order_by('symbol')[:50]):
            row = {'symbol': target.symbol, 'action': 'HOLD', 'reason': '',
                   'net_return_pct': None, 'winrate_pct': None,
                   'trades_count': 0, 'error': ''}
            try:
                # Сводка по десяткам пар не должна дёргать LLM-арбитра и
                # внешние снимки на каждую пару: нужен только сигнал по правилам.
                live = StrategyStudioService.evaluate_live(cfg, target)
                bt = StrategyStudioService.backtest(cfg, target, limit=500)
            except (ValueError, TypeError) as exc:
                row['error'] = str(exc)[:200]
            else:
                row.update({
                    'action': live.get('action') or 'HOLD',
                    'reason': live.get('reason') or '',
                    'net_return_pct': bt.get('net_return_pct'),
                    'winrate_pct': bt.get('winrate_pct'),
                    'trades_count': bt.get('trades_count') or 0,
                    'error': bt.get('error') or '',
                })
            rows.append(row)
        return JsonResponse({'ok': True, 'all_pairs': True, 'rows': rows})

    try:
        live = StrategyStudioService.evaluate_with_arbiter(cfg, pair, account, settings=settings)
        bt = StrategyStudioService.backtest(cfg, pair, limit=500)
    except (ValueError, TypeError) as exc:
        return _error(exc, 400)

    return JsonResponse({'ok': True, 'live': live, 'backtest': bt})


# ---------------------------------------------------------------------------
# 7. Interactive AI Trading Advisor (/advisor/)
# ---------------------------------------------------------------------------

def get_review_idea(user, account, idea_id) -> SignalIdea:
    if not str(idea_id).isascii() or not str(idea_id).isdigit() or len(str(idea_id)) > 18:
        raise Http404
    return get_object_or_404(SignalIdea.objects.select_related('account', 'pair'), pk=idea_id,
                             account=account, account__user=user, pair__exchange=account)


def _advisor_review(request):
    account_id = request.GET.get('account_id', '')
    if not account_id.isascii() or not account_id.isdigit() or len(account_id) > 18:
        raise Http404
    account = get_object_or_404(ExchangeAccount, pk=account_id, user=request.user)
    idea = get_review_idea(request.user, account, request.GET['idea_id'])
    tab = 'observed' if request.GET.get('tab') == 'observed' else 'passed'
    now = timezone.now()
    snapshot = review_snapshot(idea, now)
    tab = snapshot['current_tab'] or tab
    anchor = f'idea-{idea.pk}' if snapshot['current_tab'] else 'signal-ideas'
    if request.method == 'POST' and request.POST.get('action') == 'review_signal' and snapshot['available']:
        profile = UserTradingProfile.objects.filter(user=request.user).first()
        result = NautilusAdvisorService.review_signal(account, snapshot['facts'], profile)
        SignalReview.objects.create(idea=idea, user=request.user, requested_at=now, answered_at=timezone.now(),
                                    price=snapshot['price'], price_at=snapshot['price_at'],
                                    price_source=snapshot['price_source'], radar_snapshot_at=snapshot['radar_snapshot_at'],
                                    **result)
        return redirect(f"{reverse('advisor')}?account_id={account.pk}&idea_id={idea.pk}&tab={tab}")
    return render(request, 'advisor.html', {
        'nav_active': 'advisor', 'account': account, 'idea': idea, 'snapshot': snapshot,
        'reviews': idea.reviews.filter(user=request.user).order_by('-answered_at', '-pk'),
        'return_url': f"{reverse('signals_desk')}?account_id={account.pk}&tab={tab}#{anchor}",
    })


@login_required
def advisor_view(request):
    if 'idea_id' in request.GET:
        return _advisor_review(request)
    from apps.exchanges.models import TradingPair
    accounts, account = _resolve_user_account(request.user, request.GET.get('account_id'))
    pairs = _ensure_default_pairs(account)
    if not pairs.exists():
        all_p = TradingPair.objects.filter(exchange=account).order_by('symbol')
        clean_ids = [p.id for p in all_p if '-' not in p.symbol and p.symbol.count('/') == 1]
        pairs = all_p.filter(id__in=clean_ids) if clean_ids else all_p
    requested_chat = str(request.GET.get('chat') or '').strip() or None
    chats = NautilusAdvisorService.list_chats(user=request.user)
    active_chat = NautilusAdvisorService.get_chat(chat_id=requested_chat, limit=50, user=request.user)
    # Таймфрейм по умолчанию берём из рабочего набора: совет по 4h бесполезен,
    # если система торгует эту пару на 1d. Без плана — 1d: часовые и
    # четырёхчасовые связки в наборе не используются.
    plan_tf_by_symbol, default_tf = _advisor_plan_timeframes(account)
    return render(request, 'advisor.html', {
        'nav_active': 'advisor',
        'accounts': accounts,
        'account': account,
        'pairs': pairs,
        'chats': chats,
        'active_chat': active_chat,
        'chats_json': json.dumps(chats, ensure_ascii=False),
        'active_chat_id': active_chat['id'],
        'history': active_chat['messages'],
        'advisor_config': NautilusAdvisorService.get_config(mask_secret=True),
        'advisor_config_json': json.dumps(NautilusAdvisorService.get_config(mask_secret=True), ensure_ascii=False),
        'tg_status': RuntimeServiceManager.status().get('telegram_advisor', {}),
        'advisor_default_tf': default_tf,
        'advisor_plan_tf': plan_tf_by_symbol,
    })


def _advisor_plan_timeframes(account) -> tuple[dict, str]:
    """Таймфреймы рабочего набора для советника.

    Возвращает словарь «символ → таймфрейм» и значение по умолчанию:
    самый частый таймфрейм набора, иначе 1d.
    """
    from collections import Counter

    from apps.strategies.models import SignalPlanLink

    mapping: dict = {}
    if account is not None:
        links = (
            SignalPlanLink.objects.filter(pair__exchange=account, is_enabled=True)
            .select_related('pair')
            .order_by('priority', 'id')
        )
        for link in links:
            # Первая связка пары задаёт таймфрейм: при нескольких стратегиях
            # на одной паре советнику нужен один горизонт, а не список.
            mapping.setdefault(link.pair.symbol, link.timeframe)
    if not mapping:
        return {}, '1d'
    most_common = Counter(mapping.values()).most_common(1)[0][0]
    return mapping, most_common


@login_required
def api_advisor_config(request):
    if request.method == 'GET':
        if str(request.GET.get('action') or '').strip().lower() == 'models':
            wants_refresh = str(request.GET.get('refresh') or '').strip() in ('1', 'true', 'yes')
            result = NautilusAdvisorService.list_models(
                str(request.GET.get('backend') or '').strip(),
                # Сброс кэша запускает дочерний процесс — только для staff.
                refresh=wants_refresh and request.user.is_staff,
            )
            return JsonResponse(result)
        return JsonResponse({
            'ok': True,
            'config': NautilusAdvisorService.get_config(mask_secret=True),
            'telegram_advisor': RuntimeServiceManager.status().get('telegram_advisor', {}),
        })
    if request.method != 'POST':
        return _error("Метод не поддерживается.", 405)
    if not request.user.is_staff:
        return _error(
            "Изменение глобальной конфигурации советника доступно только администратору (staff).",
            403,
        )
    try:
        data = _parse_json_body(request)
    except (ValueError, RuntimeError) as exc:
        return _error(exc, 400)
    # Заявка страницы вынимается из тела до любой ветки: она не должна
    # просочиться ни в ответ, ни в проверку подключения, ни в файл.
    page_profile_id = data.pop('active_profile_id', None)
    if str(data.get('action') or '').strip().lower() == 'test':
        result = NautilusAdvisorService.check_connection(str(data.get('backend') or ''))
        return JsonResponse({'ok': result['ok'], 'check': result})
    if SystemGlobalSettings.get_settings().active_llm_profile_id or page_profile_id:
        # Пока профиль активен, он и есть источник истины. Если записать его
        # backend/model/base_url в файл, эти значения переживут отключение
        # профиля, и советник продолжит ходить на чужой адрес уже без профиля.
        # Поведение (промпт, усилие, контекст) в файле живёт всегда.
        #
        # Вторая половина условия — заявка самой страницы: профиль могли
        # отключить в другой вкладке, а старая страница всё ещё держит его
        # значения в скрытых легаси-полях. Берём безопасное надмножество:
        # режем и тогда, когда профиль активен по мнению страницы.
        for provider_key in ('backend', 'model', 'base_url'):
            data.pop(provider_key, None)
        if not str(data.get('api_key') or '').strip():
            # Пустое поле ключа в скрытой легаси-форме значит «не менять».
            # Без этого `save_config` взял бы ключ активного профиля из
            # `get_config` и переписал его в AdvisorCredential: после отключения
            # профиля этот ключ ушёл бы на адрес по умолчанию, то есть на чужой
            # хост. Явно заданный ключ и `clear_api_key` не трогаем.
            data.pop('api_key', None)
    saved = NautilusAdvisorService.save_config(data)
    return JsonResponse({'ok': True, 'config': saved})


# Профили, которые можно сделать активными: OpenAI-compat, Gemini, Anthropic и CLI-провайдеры.
_LLM_ACTIVATABLE_KINDS = ('openai_compat', 'google', 'anthropic', *CLI_PROVIDER_KINDS)
_LLM_PROFILE_KINDS = tuple(kind for kind, _label in LLMProviderProfile.KIND_CHOICES)


def _clear_active_llm_profile(profile: LLMProviderProfile) -> None:
    """Отключённый профиль не должен остаться системным.

    Тело живёт в реестре провайдеров: тот же сброс нужен админке, а
    `apps.decision` не должен зависеть от `apps.execution`.
    """
    clear_active_profile(profile)


def _llm_profile_payload(profile: LLMProviderProfile) -> dict:
    """Публичное представление профиля.

    Ключ наружу не отдаётся ни в каком виде — только признак `has_api_key`:
    секрет не должен попасть ни в JSON, ни в шаблон, ни в лог.
    """
    is_cli = profile.kind in CLI_PROVIDER_KINDS
    cli_installed = bool(shutil.which(CLI_PROVIDER_BINARIES[profile.kind])) if is_cli else None
    return {
        'id': profile.pk,
        'name': profile.name,
        'kind': profile.kind,
        'base_url': profile.base_url,
        'default_model': profile.default_model,
        'max_tokens': profile.max_tokens,
        'timeout_sec': profile.timeout_sec,
        'is_active': profile.is_active,
        'has_api_key': profile.has_key,
        'is_cli': is_cli,
        'cli_installed': cli_installed,
    }


def _llm_profile_from_request(data: dict, profile: LLMProviderProfile | None = None):
    """Создать или обновить профиль из тела запроса.

    Пустой `api_key` при обновлении сохраняет действующий ключ: форма приходит
    с пустым полем, чтобы не показывать секрет, и затирать его нельзя.
    """
    name = str(data.get('name') or '').strip()[:64]
    if not name:
        return None, _error("Укажите название профиля.", 400)
    kind = str(data.get('kind') or '').strip() or (profile.kind if profile else 'openai_compat')
    if kind not in _LLM_PROFILE_KINDS:
        return None, _error("Неизвестный тип провайдера.", 400)

    if profile is None:
        profile = LLMProviderProfile()
    previous_kind = profile.kind if profile.pk is not None else None
    profile.name = name
    profile.kind = kind
    if 'base_url' in data:
        profile.base_url = str(data.get('base_url') or '').strip()[:240]
    if 'default_model' in data:
        profile.default_model = str(data.get('default_model') or '').strip()[:120]
    if 'max_tokens' in data:
        max_tokens = safe_int(data.get('max_tokens'))
        if max_tokens is not None and max_tokens > 0:
            profile.max_tokens = max_tokens
    if 'timeout_sec' in data:
        timeout_sec = safe_int(data.get('timeout_sec'))
        if timeout_sec is not None and timeout_sec > 0:
            profile.timeout_sec = timeout_sec
    if isinstance(data.get('is_active'), bool):
        profile.is_active = data['is_active']
    if isinstance(data.get('extra_headers'), dict):
        profile.extra_headers = data['extra_headers']
    if kind in CLI_PROVIDER_KINDS:
        # Локальные CLI-провайдеры работают через установленный бинарник и не
        # используют API-ключи или внешний base_url.
        profile.api_key = ''
        profile.base_url = ''
    elif data.get('clear_api_key'):
        profile.api_key = ''
    else:
        new_key = str(data.get('api_key') or '').strip()
        if new_key:
            profile.api_key = new_key
        elif previous_kind is not None and previous_kind != kind:
            # Ключ одного вендора не переносится на хост другого: профиль с
            # прежним ключом и новым типом отправил бы секрет Google на
            # Anthropic и наоборот. Смена типа без нового ключа стирает
            # сохранённый — ниже профиль без ключа выйдет из работы.
            profile.api_key = ''
    profile.save()
    requires_key = profile.kind not in CLI_PROVIDER_KINDS
    kind_changed = previous_kind is not None and previous_kind != kind
    if (requires_key and not profile.api_key) or not profile.is_active or kind_changed:
        # Активный профиль без обязательного ключа, с признаком «отключён»
        # или после смены типа перестаёт быть системным.
        _clear_active_llm_profile(profile)
    return profile, None


def _profile_kind_conflict(data: dict, profile) -> JsonResponse | None:
    """Смена типа у сохранённого профиля, при которой взялся бы старый ключ.

    Черновой адрес в теле снимает проблему: тогда ни один эндпоинт не берёт
    сохранённый ключ (`_profiles_models_response`, `_llm_probe_spec`), и
    «бесключевой» сценарий вроде Ollama остаётся разрешённым. Новый ключ в
    теле тоже снимает: он заменит сохранённый. Во всех остальных случаях
    сохранённый ключ одного вендора ушёл бы на хост другого.
    """
    if profile is None:
        return None
    if not profile.api_key:
        # Переносить нечего: у профиля нет сохранённого секрета, значит
        # запрещать нечего — пусть работает бесключевой сценарий вроде Ollama.
        return None
    kind = str(data.get('kind') or '').strip()
    if not kind or kind == profile.kind:
        return None
    if str(data.get('api_key') or '').strip():
        return None
    if data.get('base_url') is not None:
        return None
    return _error(
        "Тип провайдера изменён, но профиль не сохранён. "
        "Сохраните профиль, затем повторите.",
        400,
    )


def _llm_probe_spec(data: dict, profile: LLMProviderProfile | None = None) -> dict:
    """Собрать spec для теста провайдера: тело поверх сохранённого профиля.

    Черновой адрес разрешает ключ только из тела. Иначе сохранённый секрет
    ушёл бы на хост, который выбрала вызывающая сторона, — то же правило,
    что и в `NautilusAdvisorService.list_models`.
    """
    draft_base_url = data.get('base_url')
    spec: dict = {}
    if profile is not None:
        spec = {
            'kind': profile.kind,
            'base_url': profile.base_url,
            'api_key': profile.api_key,
            'default_model': profile.default_model,
            'max_tokens': profile.max_tokens,
            'timeout_sec': profile.timeout_sec,
            'extra_headers': dict(profile.extra_headers or {}),
        }
    spec.setdefault('kind', 'openai_compat')
    spec.setdefault('base_url', '')
    spec.setdefault('api_key', '')
    spec.setdefault('default_model', '')
    spec.setdefault('max_tokens', 0)
    spec.setdefault('timeout_sec', 0)
    spec.setdefault('extra_headers', {})

    kind = str(data.get('kind') or '').strip()
    if kind:
        spec['kind'] = kind
    if draft_base_url is not None:
        spec['base_url'] = str(draft_base_url).strip()
        spec['api_key'] = str(data.get('api_key') or '').strip()
        # Дополнительные заголовки могут нести учётные данные. Черновой адрес
        # выбирает вызывающая сторона, поэтому сохранённые заголовки туда не
        # уходят: остаются только присланные в теле.
        spec['extra_headers'] = {}
    else:
        draft_key = str(data.get('api_key') or '').strip()
        if draft_key:
            spec['api_key'] = draft_key
    model = str(data.get('default_model') or '').strip()
    if model:
        spec['default_model'] = model
    max_tokens = safe_int(data.get('max_tokens'))
    if max_tokens is not None and max_tokens > 0:
        spec['max_tokens'] = max_tokens
    timeout_sec = safe_int(data.get('timeout_sec'))
    if timeout_sec is not None and timeout_sec > 0:
        spec['timeout_sec'] = timeout_sec
    if isinstance(data.get('extra_headers'), dict):
        spec['extra_headers'] = data['extra_headers']
    return spec


@login_required
def api_advisor_profiles(request):
    """Реестр LLM-провайдеров: список, создание, правка, отключение, активация.

    Чтение тоже только для staff: профиль содержит адрес и ключ, а список
    открывает путь к системным настройкам советника.
    """
    if not request.user.is_staff:
        return _error(
            "Управление профилями провайдеров доступно только администратору (staff).",
            403,
        )
    if request.method == 'GET':
        return JsonResponse({
            'ok': True,
            'profiles': [_llm_profile_payload(p) for p in LLMProviderProfile.objects.all()],
            'active_profile_id': SystemGlobalSettings.get_settings().active_llm_profile_id,
        })
    if request.method != 'POST':
        return _error("Метод не поддерживается.", 405)
    try:
        data = _parse_json_body(request)
    except (ValueError, RuntimeError) as exc:
        return _error(exc, 400)

    action = str(data.get('action') or '').strip().lower()
    if action in ('create', 'update'):
        profile = None
        if action == 'update':
            profile = LLMProviderProfile.objects.filter(
                pk=safe_int(data.get('profile_id')),
            ).first()
            if profile is None:
                return _error("Профиль не найден.", 404)
        profile, failure = _llm_profile_from_request(data, profile)
        if failure is not None:
            return failure
        return JsonResponse({'ok': True, 'profile': _llm_profile_payload(profile)})

    if action not in ('delete', 'activate', 'deactivate'):
        return _error(f"Неизвестное действие: {action or 'пустое'}", 400)

    profile = LLMProviderProfile.objects.filter(
        pk=safe_int(data.get('profile_id')),
    ).first()
    if profile is None:
        return _error("Профиль не найден.", 404)

    if action == 'delete':
        # Удаление жёсткое: строка исчезает вместе с ключом. Иначе через
        # интерфейс нельзя стереть сохранённый секрет, а «удалённый» профиль
        # возвращался бы после перезагрузки страницы. Единственная ссылка на
        # профиль — `active_llm_profile` с `on_delete=SET_NULL`, поэтому
        # сначала снимаем её, затем удаляем строку.
        _clear_active_llm_profile(profile)
        profile.delete()
        return JsonResponse({'ok': True})

    if action == 'deactivate':
        # Отключение мягкое и не проверяет ключ с адресом: уйти из работы
        # можно всегда, профиль остаётся в реестре.
        profile.is_active = False
        profile.save()
        _clear_active_llm_profile(profile)
        return JsonResponse({'ok': True, 'profile': _llm_profile_payload(profile)})

    if profile.kind in CLI_PROVIDER_KINDS:
        binary = CLI_PROVIDER_BINARIES[profile.kind]
        if not shutil.which(binary):
            return _error(f"CLI '{binary}' не найден в PATH.", 400)
    else:
        if not profile.has_key:
            return _error("Нельзя активировать профиль без API-ключа.", 400)
        if profile.kind == 'openai_compat' and not str(profile.base_url or '').strip():
            # С ключом и пустым адресом советник отправил бы этот ключ на публичный
            # адрес OpenAI — тот же случай, который `probe` отказывается проверять.
            # Gemini и Anthropic адрес не используют, поэтому для них проверки нет:
            # иначе такой профиль нельзя было бы активировать вовсе (поле скрыто).
            return _error("Укажите адрес API (base_url) перед активацией.", 400)
    if profile.kind not in _LLM_ACTIVATABLE_KINDS:
        return _error("Этот тип провайдера нельзя сделать активным.", 400)
    # Активация возвращает профиль в работу, даже если он был отключён.
    profile.is_active = True
    profile.save()
    settings_obj = SystemGlobalSettings.get_settings()
    settings_obj.active_llm_profile = profile
    settings_obj.save()
    return JsonResponse({'ok': True, 'profile': _llm_profile_payload(profile)})


def _profiles_models_response(data: dict) -> JsonResponse:
    """Разобрать запрос списка моделей и ответить провайдеру.

    `data` — обычный словарь с ключами `kind`, `profile_id`, `base_url`,
    `api_key`, `refresh`. Отсутствие `base_url` (`None`) значит «работай по
    сохранённому адресу», пустая строка — «адреса нет»: это разные вещи.
    """
    profile = None
    profile_id = safe_int(data.get('profile_id'))
    if profile_id is not None:
        profile = LLMProviderProfile.objects.filter(pk=profile_id).first()
        if profile is None:
            return _error("Профиль не найден.", 404)
    conflict = _profile_kind_conflict(data, profile)
    if conflict is not None:
        return conflict
    kind = str(data.get('kind') or '').strip()
    draft_base_url = data.get('base_url')
    if draft_base_url is not None:
        # Черновой адрес: ключ только из черновика, сохранённый не подставляем.
        base_url = str(draft_base_url).strip()
        api_key = str(data.get('api_key') or '').strip() or None
        if profile is not None and not kind:
            kind = profile.kind
    elif profile is not None:
        base_url = profile.base_url
        # Ключ из тела заменяет сохранённый: иначе набранный ключ молча
        # игнорировался бы, а к провайдеру ушёл бы прежний секрет.
        api_key = str(data.get('api_key') or '').strip() or profile.api_key or None
        kind = kind or profile.kind
    else:
        base_url = None
        api_key = str(data.get('api_key') or '').strip() or None
    wants_refresh = str(data.get('refresh') or '').strip().lower() in ('1', 'true', 'yes')
    result = NautilusAdvisorService.list_models(
        kind, refresh=wants_refresh, base_url=base_url, api_key=api_key,
    )
    return JsonResponse(result)


@login_required
def api_advisor_profiles_models(request):
    """Список моделей провайдера для сохранённого профиля или черновика.

    Не-админу недоступен: список может дотянуться до системного ключа.
    GET оставлен для совместимости, но черновой ключ из строки запроса не
    читается: строка запроса попадает в журналы доступа сервера (dev-сервер,
    gunicorn, nginx пишут её целиком). Секрет принимается только телом POST.
    """
    if not request.user.is_staff:
        return _error("Список моделей доступен только администратору (staff).", 403)
    if request.method == 'GET':
        return _profiles_models_response({
            'kind': request.GET.get('kind'),
            'profile_id': request.GET.get('profile_id'),
            'base_url': request.GET.get('base_url'),
            # Ключ из query не берём никогда: он уже в журнале, а подставлять
            # его в запрос к провайдеру незачем.
            'api_key': '',
            'refresh': request.GET.get('refresh'),
        })
    if request.method != 'POST':
        return _error("Метод не поддерживается.", 405)
    try:
        data = _parse_json_body(request)
    except (ValueError, RuntimeError) as exc:
        return _error(exc, 400)
    return _profiles_models_response(data)


@login_required
@require_POST
def api_advisor_profiles_test(request):
    """Быстрый или полный тест провайдера без сохранения профиля."""
    if not request.user.is_staff:
        return _error("Тест провайдера доступен только администратору (staff).", 403)
    try:
        data = _parse_json_body(request)
    except (ValueError, RuntimeError) as exc:
        return _error(exc, 400)
    profile = None
    profile_id = safe_int(data.get('profile_id'))
    if profile_id is not None:
        profile = LLMProviderProfile.objects.filter(pk=profile_id).first()
        if profile is None:
            return _error("Профиль не найден.", 404)
    conflict = _profile_kind_conflict(data, profile)
    if conflict is not None:
        return conflict
    mode = str(data.get('mode') or 'quick').strip().lower()
    if mode not in ('quick', 'full'):
        return _error("Неизвестный режим проверки.", 400)
    spec = _llm_probe_spec(data, profile)
    result = probe_full(spec) if mode == 'full' else probe_quick(spec)
    return JsonResponse({**result, 'ok': bool(result.get('ok'))})


@login_required
@require_POST
def api_advisor_ask(request):
    try:
        data = _parse_json_body(request)
    except (ValueError, RuntimeError) as exc:
        return _error(exc, 400)

    action = str(data.get('action') or '').strip().lower()
    chat_id = str(data.get('chat_id') or '').strip() or None

    if action == 'list_chats':
        return JsonResponse({'ok': True, 'chats': NautilusAdvisorService.list_chats(user=request.user)})
    if action == 'select_chat':
        chat = NautilusAdvisorService.get_chat(chat_id=chat_id, limit=50, user=request.user)
        chats = NautilusAdvisorService.list_chats(user=request.user)
        return JsonResponse({'ok': True, 'chat': chat, 'chats': chats})
    if action == 'new_chat':
        chat = NautilusAdvisorService.create_chat(title=str(data.get('title') or ''), user=request.user)
        chats = NautilusAdvisorService.list_chats(user=request.user)
        return JsonResponse({'ok': True, 'chat': chat, 'chats': chats})
    if action == 'rename_chat':
        try:
            chat = NautilusAdvisorService.rename_chat(
                chat_id=str(data.get('chat_id') or ''),
                title=str(data.get('title') or ''),
                user=request.user,
            )
        except ValueError as exc:
            return _error(exc, 400)
        chats = NautilusAdvisorService.list_chats(user=request.user)
        return JsonResponse({'ok': True, 'chat': chat, 'chats': chats})
    if action == 'delete_chat':
        active_chat = NautilusAdvisorService.delete_chat(
            chat_id=str(data.get('chat_id') or ''),
            user=request.user,
        )
        chats = NautilusAdvisorService.list_chats(user=request.user)
        return JsonResponse({'ok': True, 'chat': active_chat, 'chats': chats})
    if action == 'clear':
        NautilusAdvisorService.clear_history(chat_id=chat_id, user=request.user)
        chat = NautilusAdvisorService.get_chat(chat_id=chat_id, limit=50, user=request.user)
        chats = NautilusAdvisorService.list_chats(user=request.user)
        return JsonResponse({'ok': True, 'chat': chat, 'chats': chats})
    if action == 'delete_message':
        msg_id = str(data.get('msg_id') or '').strip()
        chat = NautilusAdvisorService.delete_message(chat_id=chat_id, msg_id=msg_id, user=request.user)
        chats = NautilusAdvisorService.list_chats(user=request.user)
        return JsonResponse({'ok': True, 'chat': chat, 'chats': chats})

    if action == 'status':
        # Non-staff передают свой user.id как owner_id; staff может omit для global access.
        owner_id = None if request.user.is_staff else request.user.id
        status = get_advisor_status(data.get('request_id'), owner_id=owner_id)
        return JsonResponse({'ok': True, 'status': status, **status})
    if action == 'cancel':
        request_id = str(data.get('request_id') or '').strip()
        owner_id = None if request.user.is_staff else request.user.id
        cancelled = cancel_advisor_request(request_id, owner_id=owner_id)
        return JsonResponse({
            'ok': True,
            'cancelled': cancelled,
            'status': get_advisor_status(request_id, owner_id=owner_id),
        })
    if action == 'feedback':
        msg_id = str(data.get('msg_id') or '').strip()
        rating = str(data.get('rating') or '').strip().lower()
        try:
            chat = NautilusAdvisorService.set_message_feedback(
                chat_id=chat_id, msg_id=msg_id, rating=rating, user=request.user,
            )
        except ValueError as exc:
            return _error(exc, 400)
        return JsonResponse({
            'ok': True,
            'chat': chat,
            'feedback': {'msg_id': msg_id, 'rating': rating},
        })
    if action == 'export_chat':
        markdown = NautilusAdvisorService.export_chat_markdown(chat_id=chat_id, user=request.user)
        return JsonResponse({'ok': True, 'markdown': markdown})
    if action == 'set_chat_settings':
        chat_settings = data.get('settings')
        if not isinstance(chat_settings, dict):
            return _error("Параметры чата должны быть JSON-объектом.", 400)
        try:
            chat = NautilusAdvisorService.set_chat_settings(
                chat_id, chat_settings, user=request.user,
            )
        except ValueError as exc:
            return _error(exc, 400)
        return JsonResponse({'ok': True, 'chat': chat, 'settings': chat.get('settings') or {}})
    if action == 'set_chat_tags':
        tags = data.get('tags')
        if not isinstance(tags, (list, tuple)):
            return _error("Теги чата должны быть списком строк.", 400)
        try:
            chat = NautilusAdvisorService.set_chat_tags(chat_id, tags, user=request.user)
        except ValueError as exc:
            return _error(exc, 400)
        return JsonResponse({'ok': True, 'chat': chat, 'tags': chat.get('tags') or []})
    if action == 'search_chats':
        return JsonResponse({
            'ok': True,
            'chats': NautilusAdvisorService.search_chats(str(data.get('q') or ''), user=request.user),
        })
    if action == 'telegram_status':
        tg = RuntimeServiceManager.status().get('telegram_advisor', {}) or {}
        # Очередь Telegram и очередь запросов советника — разные вещи: не подменяем одну другой.
        raw_queue = tg.get('queue')
        try:
            queue = None if raw_queue is None else max(0, int(raw_queue))
        except (TypeError, ValueError):
            queue = None
        return JsonResponse({
            'ok': True,
            'enabled': bool(tg.get('running')),
            'status': str(tg.get('last_status') or 'Остановлен'),
            'last_message_at': tg.get('last_message_at') or tg.get('last_run'),
            'queue': queue,
            'advisor_queue': get_advisor_queue_size(),
            'telegram': tg,
        })

    _, account = _resolve_user_account(request.user, data.get('account_id'))
    profile, _ = UserTradingProfile.objects.get_or_create(user=request.user)
    raw_show_reasoning = data.get('show_reasoning')
    show_reasoning = None if raw_show_reasoning is None else bool(raw_show_reasoning)
    raw_attachments = data.get('attachments')
    attachments = raw_attachments if isinstance(raw_attachments, list) else None
    raw_attach_context = data.get('attach_context')
    attach_context = None if raw_attach_context is None else bool(raw_attach_context)

    # M-04: генерируем cryptographic UUID сервер-side, если клиент не прислал request_id.
    # Клиентский request_id принадлежит другому пользователю — отклоняем до вызова провайдера.
    import uuid as _uuid
    request_id = str(data.get('request_id') or '').strip() or None
    if request_id is None:
        request_id = str(_uuid.uuid4())
    owner_id = None if request.user.is_staff else request.user.id
    # Проверяем владение до вызова NautilusAdvisorService.ask (который вызовет провайдер).
    from apps.decision.advisor import _advisor_requests, _advisor_requests_lock
    with _advisor_requests_lock:
        existing = _advisor_requests.get(request_id)
        if existing is not None:
            existing_owner = existing.get('owner_id')
            # Trusted caller (owner_id=None, e.g. staff) has global access.
            if owner_id is not None:
                # Legacy-запись без owner_id доступна только доверенным вызывающим.
                if existing_owner is None:
                    return _error("Запрос с таким request_id принадлежит другому пользователю.", 403)
                if existing_owner != owner_id:
                    return _error("Запрос с таким request_id принадлежит другому пользователю.", 403)
    try:
        entry = NautilusAdvisorService.ask(
            question=str(data.get('question') or ''),
            account=account,
            symbol=str(data.get('symbol') or '').strip() or None,
            timeframe=str(data.get('timeframe') or '4h'),
            user_profile=profile,
            chat_id=chat_id,
            user=request.user,
            reasoning_effort=str(data.get('effort') or data.get('reasoning_effort') or '').strip().lower() or None,
            show_reasoning=show_reasoning,
            attachments=attachments,
            request_id=request_id,
            regenerate=bool(data.get('regenerate')),
            regenerate_msg_id=str(data.get('regenerate_msg_id') or '').strip() or None,
            model_override=str(data.get('model') or '').strip() or None,
            attach_context=attach_context,
        )
    except AdvisorCancelledError as exc:
        return JsonResponse({'ok': False, 'cancelled': True, 'error': str(exc)}, status=200)
    except (ValueError, RuntimeError) as exc:
        return _error(exc, 400)
    chats = NautilusAdvisorService.list_chats(user=request.user)
    return JsonResponse({'ok': True, 'entry': entry, 'chats': chats, 'request_id': request_id})
