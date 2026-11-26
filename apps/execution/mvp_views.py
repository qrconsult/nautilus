"""Views & JSON APIs for Multi-Exchange Switcher, Cross-Exchange Arbitrage, Knowledge RAG, and MCP Agents."""

from __future__ import annotations

import json
from decimal import Decimal

import ccxt
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_GET, require_POST
from django.utils import timezone

from apps.accounts.models import UserTradingProfile
from apps.core.models import SystemHeartbeat
from apps.core.runtime_manager import RuntimeServiceManager
from apps.decision.advisor import NautilusAdvisorService
from apps.decision.influencer_context import InfluencerContextService
from apps.decision.rag import KnowledgeRAGService
from apps.decision.sources import KnowledgeSourcesService
from apps.execution.terminal_api import (
    _account_summary,
    _ensure_default_pairs,
    _error,
    _parse_json_body,
    _resolve_user_account,
)
from apps.exchanges.models import ExchangeAccount
from apps.strategies.arbitrage import (
    DEFAULT_ARB_EXCHANGES,
    DEFAULT_ARB_SYMBOLS,
    CrossExchangeArbitrageScanner,
)
from apps.strategies.studio import StrategyStudioService

POPULAR_EXCHANGES = (
    'bybit', 'binance', 'okx', 'bitget', 'gateio',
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
    except ValueError as exc:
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
    accounts, account = _resolve_user_account(request.user, request.GET.get('account_id'))
    return render(request, 'arbitrage.html', {
        'nav_active': 'arbitrage',
        'accounts': accounts,
        'account': account,
        'default_exchanges': list(DEFAULT_ARB_EXCHANGES),
        'default_symbols': ', '.join(DEFAULT_ARB_SYMBOLS),
    })


@login_required
@require_POST
def api_arbitrage_scan(request):
    try:
        data = _parse_json_body(request)
    except ValueError as exc:
        return _error(exc, 400)

    exchanges = data.get('exchanges') or list(DEFAULT_ARB_EXCHANGES)
    if isinstance(exchanges, str):
        exchanges = [x.strip() for x in exchanges.split(',') if x.strip()]
    raw_symbols = data.get('symbols') or list(DEFAULT_ARB_SYMBOLS)
    if isinstance(raw_symbols, str):
        raw_symbols = [x.strip() for x in raw_symbols.split(',') if x.strip()]

    try:
        notional = float(data.get('notional_usd') or 1000.0)
    except (TypeError, ValueError):
        notional = 1000.0

    result = CrossExchangeArbitrageScanner.scan(
        exchanges=exchanges[:8],
        symbols=raw_symbols[:15],
        notional_usd=notional,
    )
    return JsonResponse({'ok': True, **result})


# ---------------------------------------------------------------------------
# 3. Knowledge RAG (/knowledge/)
# ---------------------------------------------------------------------------

@login_required
def knowledge_view(request):
    accounts, account = _resolve_user_account(request.user, request.GET.get('account_id'))
    pairs = _ensure_default_pairs(account)
    bases = list(pairs.values_list('base_asset', flat=True))
    initial = KnowledgeRAGService.search('', limit=15)
    sources = KnowledgeSourcesService.list_sources()
    intel = InfluencerContextService.get_multi_source_context(limit=25, watchlist_bases=bases or None)
    return render(request, 'knowledge.html', {
        'nav_active': 'knowledge',
        'accounts': accounts,
        'account': account,
        'initial': initial,
        'sources': sources,
        'intel': intel,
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
    try:
        saved = KnowledgeRAGService.upload_text_document(uploaded.name, uploaded.read())
    except ValueError as exc:
        return _error(exc, 400)
    return JsonResponse({'ok': True, 'file': saved})


@login_required
@require_POST
def api_knowledge_note(request):
    try:
        data = _parse_json_body(request)
    except ValueError as exc:
        return _error(exc, 400)

    action = str(data.get('action') or 'add').strip().lower()
    if action == 'delete':
        ok = KnowledgeRAGService.delete_note(str(data.get('note_id') or ''))
        if not ok:
            return _error("Заметка не найдена.", 404)
        return JsonResponse({'ok': True})

    try:
        note = KnowledgeRAGService.add_note(
            title=data.get('title', ''),
            body=data.get('body', ''),
            category=data.get('category', 'macro'),
            tags=data.get('tags', ''),
            user_id=request.user.id,
        )
    except ValueError as exc:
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
    except ValueError as exc:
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

    if action == 'sync_one':
        try:
            res = KnowledgeSourcesService.sync_one(str(data.get('source_id') or ''), limit=15)
            return JsonResponse({'ok': True, 'synced': [res], 'errors': []})
        except Exception as exc:
            return _error(exc, 400)

    if action == 'sync_rss':
        res = KnowledgeSourcesService.sync_all(kinds=('rss',), limit=15)
        return JsonResponse({'ok': True, **res})

    if action == 'sync_youtube':
        res = KnowledgeSourcesService.sync_all(kinds=('youtube',), limit=5)
        return JsonResponse({'ok': True, **res})

    return _error(f"Неизвестное действие: {action}", 400)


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


@login_required
@require_POST
def api_agents_mcp_test(request):
    from scripts.nautilus_mcp import call_tool

    try:
        data = _parse_json_body(request)
    except ValueError as exc:
        return _error(exc, 400)

    tool_name = str(data.get('tool') or '').strip()
    args = data.get('arguments') or {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception as exc:
            return _error(f"Некорректный JSON аргументов: {exc}", 400)

    if tool_name == 'nautilus_open_trade':
        return _error("Тестовый вызов в браузере ограничен read-only инструментами.", 400)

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
        if hb:
            age_minutes = max(0.0, (timezone.now() - hb.last_seen).total_seconds() / 60.0)
            heartbeat = {
                'last_seen': hb.last_seen.isoformat(),
                'age_minutes': round(age_minutes, 1),
                'authoritative': RuntimeServiceManager.external_scheduler_active(),
            }
        else:
            heartbeat = {'last_seen': None, 'age_minutes': None, 'authoritative': False}
        services['scheduler_heartbeat'] = heartbeat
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
    except ValueError as exc:
        return _error(exc, 400)

    service = str(data.get('service') or '').strip().lower()
    action = str(data.get('action') or '').strip().lower()

    try:
        if service in ('scheduler', 'arbitrage_rss', 'fundamentals'):
            if action == 'start':
                if service == 'scheduler' and RuntimeServiceManager.external_scheduler_active():
                    return _error(
                        "Планировщик уже работает внешним процессом; повторный запуск заблокирован.",
                        409,
                    )
                RuntimeServiceManager.start_loop(service, interval_min=data.get('interval_min'))
            elif action == 'stop':
                RuntimeServiceManager.stop_loop(service)
            else:
                return _error("Для фоновой службы используйте action='start' или 'stop'.", 400)
        elif service == 'sync_history':
            symbols = data.get('symbols') or []
            if not isinstance(symbols, list):
                symbols = [symbols]
            RuntimeServiceManager.start_history_sync(
                days=int(data.get('days') or 365),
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
    except ValueError as exc:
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
    return render(request, 'strategies_studio.html', {
        'nav_active': 'strategies',
        'accounts': accounts,
        'account': account,
        'pairs': pairs,
        'strategies_json': json.dumps(strategies, ensure_ascii=False),
    })


@login_required
def api_studio_strategies(request):
    if request.method == 'GET':
        return JsonResponse({'ok': True, 'strategies': StrategyStudioService.list_strategies()})
    if request.method != 'POST':
        return _error("Метод не поддерживается.", 405)

    try:
        data = _parse_json_body(request)
    except ValueError as exc:
        return _error(exc, 400)

    action = str(data.get('action') or 'save').strip().lower()
    try:
        if action == 'save':
            saved = StrategyStudioService.save_strategy(data.get('strategy') or data)
            return JsonResponse({'ok': True, 'strategy': saved, 'strategies': StrategyStudioService.list_strategies()})
        if action == 'delete':
            ok = StrategyStudioService.delete_strategy(str(data.get('id') or ''))
            if not ok:
                return _error("Нельзя удалить встроенный пресет или стратегия не найдена.", 400)
            return JsonResponse({'ok': True, 'strategies': StrategyStudioService.list_strategies()})
        if action == 'activate':
            active = StrategyStudioService.set_active(str(data.get('id') or ''))
            return JsonResponse({'ok': True, 'strategy': active, 'strategies': StrategyStudioService.list_strategies()})
    except ValueError as exc:
        return _error(exc, 400)
    return _error(f"Неизвестное действие: {action}", 400)


@login_required
@require_POST
def api_studio_run(request):
    from apps.exchanges.models import TradingPair
    try:
        data = _parse_json_body(request)
    except ValueError as exc:
        return _error(exc, 400)

    _, account = _resolve_user_account(request.user, data.get('account_id'))
    pairs = _ensure_default_pairs(account)
    all_pairs = TradingPair.objects.filter(exchange=account).order_by('symbol')
    symbol = str(data.get('symbol') or '').strip()
    pair = (
        (pairs.filter(symbol=symbol).first() or all_pairs.filter(symbol=symbol).first())
        if symbol else (pairs.first() or all_pairs.first())
    )
    if pair is None:
        return _error("Добавьте хотя бы одну пару в Терминале для проверки стратегии.", 400)

    cfg = data.get('strategy') or {}
    try:
        live = StrategyStudioService.evaluate_live(cfg, pair)
        bt = StrategyStudioService.backtest(cfg, pair, limit=500)
    except ValueError as exc:
        return _error(exc, 400)

    return JsonResponse({'ok': True, 'live': live, 'backtest': bt})


# ---------------------------------------------------------------------------
# 7. Interactive AI Trading Advisor (/advisor/)
# ---------------------------------------------------------------------------

@login_required
def advisor_view(request):
    from apps.exchanges.models import TradingPair
    accounts, account = _resolve_user_account(request.user, request.GET.get('account_id'))
    pairs = _ensure_default_pairs(account)
    if not pairs.exists():
        all_p = TradingPair.objects.filter(exchange=account).order_by('symbol')
        clean_ids = [p.id for p in all_p if '-' not in p.symbol and p.symbol.count('/') == 1]
        pairs = all_p.filter(id__in=clean_ids) if clean_ids else all_p
    return render(request, 'advisor.html', {
        'nav_active': 'advisor',
        'accounts': accounts,
        'account': account,
        'pairs': pairs,
        'history': NautilusAdvisorService.get_history(limit=30),
        'advisor_config': NautilusAdvisorService.get_config(mask_secret=True),
        'advisor_config_json': json.dumps(NautilusAdvisorService.get_config(mask_secret=True), ensure_ascii=False),
        'tg_status': RuntimeServiceManager.status().get('telegram_advisor', {}),
    })


@login_required
def api_advisor_config(request):
    if request.method == 'GET':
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
    except ValueError as exc:
        return _error(exc, 400)
    if str(data.get('action') or '').strip().lower() == 'test':
        result = NautilusAdvisorService.check_connection(str(data.get('backend') or ''))
        return JsonResponse({'ok': result['ok'], 'check': result})
    saved = NautilusAdvisorService.save_config(data)
    return JsonResponse({'ok': True, 'config': saved})


@login_required
@require_POST
def api_advisor_ask(request):
    try:
        data = _parse_json_body(request)
    except ValueError as exc:
        return _error(exc, 400)

    if str(data.get('action') or '').strip().lower() == 'clear':
        NautilusAdvisorService.clear_history()
        return JsonResponse({'ok': True})

    _, account = _resolve_user_account(request.user, data.get('account_id'))
    profile, _ = UserTradingProfile.objects.get_or_create(user=request.user)
    try:
        entry = NautilusAdvisorService.ask(
            question=str(data.get('question') or ''),
            account=account,
            symbol=str(data.get('symbol') or '').strip() or None,
            timeframe=str(data.get('timeframe') or '4h'),
            user_profile=profile,
        )
    except ValueError as exc:
        return _error(exc, 400)
    return JsonResponse({'ok': True, 'entry': entry})
