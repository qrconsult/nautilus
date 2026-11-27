"""
Nautilus MCP Server (stdio JSON-RPC 2.0, zero external dependencies).

Run directly by OpenCode / Hermes / Claude Desktop:
  uv run python scripts/nautilus_mcp.py --user admin
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

import django  # noqa: E402

django.setup()

from django.contrib.auth.models import User  # noqa: E402
from apps.accounts.models import SystemGlobalSettings  # noqa: E402
from apps.decision.advisor import NautilusAdvisorService  # noqa: E402
from apps.decision.fundamentals import ALL_TRACKED_SERIES, FundamentalRegimeService  # noqa: E402
from apps.decision.macro_analogs import MacroAnalogService  # noqa: E402
from apps.decision.rag import KnowledgeRAGService  # noqa: E402
from apps.execution.models import Position, TradeProposal  # noqa: E402
from apps.execution.services import ExecutionEngine  # noqa: E402
from apps.execution.terminal_api import (  # noqa: E402
    _check_live_gates,
    _ensure_default_pairs,
    _normalize_symbol,
    _resolve_user_account,
    _serialize_position,
    _serialize_proposal,
)
from apps.market_data.indicators import ALLOWED_INDICATORS, compute_chart_payload  # noqa: E402
from apps.market_data.models import GeopoliticalEvent, MacroSeriesPoint  # noqa: E402
from apps.strategies.arbitrage import CrossExchangeArbitrageScanner  # noqa: E402

TOOLS = [
    {
        'name': 'nautilus_get_watchlist',
        'description': 'List active trading pairs and exchange accounts for the Nautilus user.',
        'inputSchema': {
            'type': 'object',
            'properties': {'account_id': {'type': 'integer'}},
        },
    },
    {
        'name': 'nautilus_get_chart_indicators',
        'description': 'Fetch closed OHLCV candles and server-computed indicators (ema20/50/200, triple_supertrend, bollinger, donchian, rsi14, wavetrend, volume).',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'symbol': {'type': 'string', 'default': 'BTC/USDT:USDT'},
                'timeframe': {'type': 'string', 'enum': ['15m', '1h', '4h', '12h', '1d'], 'default': '4h'},
                'indicators': {'type': 'array', 'items': {'type': 'string'}},
                'limit': {'type': 'integer', 'default': 120},
                'account_id': {'type': 'integer'},
            },
        },
    },
    {
        'name': 'nautilus_get_positions_signals',
        'description': 'Get open positions (with R-multiple & trailing ladder) and pending trade proposals.',
        'inputSchema': {
            'type': 'object',
            'properties': {'account_id': {'type': 'integer'}},
        },
    },
    {
        'name': 'nautilus_search_knowledge',
        'description': 'Search YouTube transcripts, RSS news feeds, and user macro/news notes (RAG).',
        'inputSchema': {
            'type': 'object',
            'required': ['query'],
            'properties': {
                'query': {'type': 'string'},
                'limit': {'type': 'integer', 'default': 6},
            },
        },
    },
    {
        'name': 'nautilus_ask_advisor',
        'description': 'Ask the Nautilus AI Advisor to synthesize live candles, indicators, active Strategy Studio rules, positions, and multi-source RAG.',
        'inputSchema': {
            'type': 'object',
            'required': ['question'],
            'properties': {
                'question': {'type': 'string'},
                'symbol': {'type': 'string'},
                'timeframe': {'type': 'string', 'enum': ['15m', '1h', '4h', '12h', '1d'], 'default': '4h'},
                'account_id': {'type': 'integer'},
            },
        },
    },
    {
        'name': 'nautilus_scan_arbitrage',
        'description': 'Scan public cross-exchange price spreads and funding-rate arbitrage across CCXT exchanges.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'exchanges': {'type': 'array', 'items': {'type': 'string'}},
                'symbols': {'type': 'array', 'items': {'type': 'string'}},
                'notional_usd': {'type': 'number', 'default': 1000.0},
            },
        },
    },
    {
        'name': 'nautilus_open_trade',
        'description': 'Open a MANUAL (keyless signal) or PAPER trade through RiskManager. LIVE is blocked unless ResearchGate & allow_live_trading pass.',
        'inputSchema': {
            'type': 'object',
            'required': ['symbol', 'side', 'entry_price', 'stop_loss'],
            'properties': {
                'symbol': {'type': 'string'},
                'side': {'type': 'string', 'enum': ['LONG', 'SHORT']},
                'mode': {'type': 'string', 'enum': ['MANUAL', 'PAPER', 'LIVE'], 'default': 'MANUAL'},
                'entry_price': {'type': 'number'},
                'stop_loss': {'type': 'number'},
                'size_usd': {'type': 'number'},
                'account_id': {'type': 'integer'},
            },
        },
    },
    {
        'name': 'nautilus_get_macro_context',
        'description': 'Get point-in-time macro regime, oil shock, geopolitical stress snapshot and recent key macro series points.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'as_of': {'type': 'string'},
                'lookback_days': {'type': 'integer', 'default': 30},
            },
        },
    },
    {
        'name': 'nautilus_get_geopolitical_events',
        'description': 'List geopolitical and macro events filtered by region, topic, minimum severity, and lookback window.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'region': {'type': 'string'},
                'topic': {'type': 'string'},
                'min_severity': {'type': 'integer', 'default': 1},
                'days': {'type': 'integer', 'default': 14},
            },
        },
    },
    {
        'name': 'nautilus_oil_shock_analysis',
        'description': 'Analyze oil shock status (WTI/Brent), macro regime, geopolitical stress, and key fundamental drivers.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'as_of': {'type': 'string'},
            },
        },
    },
    {
        'name': 'nautilus_similar_historical_regimes',
        'description': 'Find historical market regimes similar to the current fundamental snapshot and forward asset outcomes (Stage 2).',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'symbol': {'type': 'string', 'default': 'BTC/USDT:USDT'},
                'horizon_days': {'type': 'integer', 'default': 14},
                'as_of': {'type': 'string'},
            },
        },
    },
    {
        'name': 'nautilus_get_market_strategies',
        'description': 'Get active strategy mode, Strategy Studio parameters, and full indicator/signal breakdown across all active trading pairs.',
        'inputSchema': {
            'type': 'object',
            'properties': {
                'timeframe': {'type': 'string', 'enum': ['15m', '1h', '4h', '12h', '1d'], 'default': '4h'},
                'account_id': {'type': 'integer'},
            },
        },
    },
]


def _parse_as_of(raw) -> datetime | None:
    if not raw:
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    text = str(raw).strip()
    if not text:
        return None
    if len(text) == 10 and 'T' not in text and ' ' not in text:
        dt = datetime.strptime(text, '%Y-%m-%d')
        return dt.replace(hour=23, minute=59, second=59, tzinfo=timezone.utc)
    dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _resolve_user(username: str | None) -> User:
    if username:
        user = User.objects.filter(username=username).first()
        if user:
            return user
    user = User.objects.order_by('id').first()
    if not user:
        raise RuntimeError("В базе данных нет ни одного пользователя Django.")
    return user


def call_tool(name: str, args: dict, username: str | None = None) -> dict:
    if name == 'nautilus_get_macro_context':
        as_of_dt = _parse_as_of(args.get('as_of'))
        lookback_days = max(1, min(int(args.get('lookback_days') or 30), 365))
        snapshot = FundamentalRegimeService.get_snapshot(as_of=as_of_dt)
        cutoff_dt = as_of_dt or datetime.now(timezone.utc)
        start_date = cutoff_dt.date() - timedelta(days=lookback_days)
        rows = (
            MacroSeriesPoint.objects.filter(
                series_code__in=ALL_TRACKED_SERIES,
                published_at__lte=cutoff_dt,
                observation_date__gte=start_date,
            )
            .order_by('series_code', 'observation_date')
        )
        series_points: dict[str, list[dict]] = {}
        for pt in rows:
            series_points.setdefault(pt.series_code, []).append({
                'date': pt.observation_date.isoformat(),
                'value': float(pt.value),
                'source': pt.source,
            })
        return {
            **snapshot,
            'lookback_days': lookback_days,
            'series': series_points,
        }

    if name == 'nautilus_get_geopolitical_events':
        days = max(1, min(int(args.get('days') or 14), 365))
        min_severity = max(1, min(int(args.get('min_severity') or 1), 5))
        since = datetime.now(timezone.utc) - timedelta(days=days)
        qs = GeopoliticalEvent.objects.filter(
            published_at__gte=since,
            severity__gte=min_severity,
        )
        region = str(args.get('region') or '').strip()
        if region:
            qs = qs.filter(region=region)
        topic = str(args.get('topic') or '').strip()
        if topic:
            qs = qs.filter(topic=topic)
        events = [
            {
                'id': ev.id,
                'source': ev.source,
                'event_date': ev.event_date.isoformat(),
                'published_at': ev.published_at.isoformat(),
                'region': ev.region,
                'topic': ev.topic,
                'title': ev.title,
                'summary': ev.summary,
                'severity': int(ev.severity),
                'tone': ev.tone,
                'fatalities': ev.fatalities,
                'url': ev.url,
            }
            for ev in qs.order_by('-severity', '-published_at')[:50]
        ]
        return {
            'count': len(events),
            'days': days,
            'events': events,
        }

    if name == 'nautilus_oil_shock_analysis':
        as_of_dt = _parse_as_of(args.get('as_of'))
        snap = FundamentalRegimeService.get_snapshot(as_of=as_of_dt)
        return {
            'as_of': snap['as_of'],
            'available': snap['available'],
            'is_fresh': snap['is_fresh'],
            'oil_shock': snap['oil_shock'],
            'macro_regime': snap['macro_regime'],
            'stress_score': snap['stress_score'],
            'geo_stress': snap['geo_stress'],
            'drivers': snap['drivers'],
            'summary_line': snap['summary_line'],
        }

    if name == 'nautilus_similar_historical_regimes':
        symbol = str(args.get('symbol') or 'BTC/USDT:USDT')
        as_of_dt = _parse_as_of(args.get('as_of'))
        horizon_days = max(1, min(int(args.get('horizon_days') or 14), 90))
        horizons = tuple(sorted({3, 7, 14, horizon_days}))
        return MacroAnalogService.find_similar_regimes(
            symbol,
            as_of=as_of_dt,
            horizons=horizons,
        )

    user = _resolve_user(username)
    accounts, account = _resolve_user_account(user, args.get('account_id'))
    pairs = _ensure_default_pairs(account)

    if name == 'nautilus_get_watchlist':
        return {
            'account': {'id': account.id, 'name': account.name, 'exchange_id': account.exchange_id},
            'accounts': [{'id': a.id, 'name': a.name, 'exchange_id': a.exchange_id} for a in accounts],
            'pairs': [p.symbol for p in pairs],
        }

    if name == 'nautilus_get_chart_indicators':
        symbol = _normalize_symbol(args.get('symbol') or 'BTC/USDT:USDT')
        pair = pairs.filter(symbol=symbol).first() or pairs.first()
        tf = args.get('timeframe') or '4h'
        inds = args.get('indicators') or list(ALLOWED_INDICATORS)
        limit = min(int(args.get('limit') or 120), 300)
        payload = compute_chart_payload(pair, tf, inds, limit=limit, fetch_if_missing=False)
        payload['candles'] = payload['candles'][-30:]
        return payload

    if name == 'nautilus_get_positions_signals':
        open_pos = Position.objects.filter(account=account, status='OPEN').select_related('pair')
        pending = TradeProposal.objects.filter(account=account, status='PENDING').select_related('pair')
        return {
            'open_positions': [_serialize_position(p) for p in open_pos],
            'pending_proposals': [_serialize_proposal(p) for p in pending],
        }

    if name == 'nautilus_search_knowledge':
        return KnowledgeRAGService.search(
            args.get('query', ''), limit=int(args.get('limit') or 6), user=user,
        )

    if name == 'nautilus_ask_advisor':
        return NautilusAdvisorService.ask(
            question=str(args.get('question') or ''),
            account=account,
            symbol=args.get('symbol'),
            timeframe=str(args.get('timeframe') or '4h'),
            save_history=False,
            user=user,
        )

    if name == 'nautilus_get_market_strategies':
        tf = args.get('timeframe') or '4h'
        ctx = NautilusAdvisorService._build_market_context('', account, symbol='ALL', tf=tf)
        return {
            'account': {'id': account.id, 'name': account.name, 'exchange_id': account.exchange_id},
            'timeframe': tf,
            'pairs_count': pairs.count(),
            'tech_lines': ctx.get('tech_lines') or [],
            'open_positions': ctx.get('pos_summary'),
            'intel_summary': (ctx.get('intel') or {}).get('summary_line', ''),
        }

    if name == 'nautilus_scan_arbitrage':
        default_syms = tuple(pairs.values_list('symbol', flat=True)) or ('BTC/USDT:USDT', 'ETH/USDT:USDT', 'SOL/USDT:USDT')
        return CrossExchangeArbitrageScanner.scan(
            exchanges=args.get('exchanges') or ('bybit', 'binance', 'okx', 'bitget'),
            symbols=args.get('symbols') or default_syms,
            notional_usd=float(args.get('notional_usd') or 1000.0),
        )

    if name == 'nautilus_open_trade':
        symbol = _normalize_symbol(args['symbol'])
        pair = pairs.filter(symbol=symbol).first()
        if not pair:
            raise ValueError(f"Пара {symbol} не найдена на счёте {account.name}.")
        mode = str(args.get('mode') or 'MANUAL').upper()
        if mode == 'LIVE':
            allowed, reason = _check_live_gates(pair, SystemGlobalSettings.get_settings())
            if not allowed:
                raise ValueError(reason)
        if mode not in ('MANUAL', 'PAPER', 'LIVE'):
            raise ValueError(f"Недопустимый режим: {mode}")
        entry = args['entry_price']
        stop = args['stop_loss']
        size_usd = args.get('size_usd') or ExecutionEngine.calculate_position_size(account, pair, entry, stop)
        pos = ExecutionEngine.open_position(
            account=account,
            pair=pair,
            side=str(args['side']).upper(),
            size_usd=size_usd,
            entry_price=entry,
            stop_loss_price=stop,
            mode=mode,
            strategy_name='mcp_agent',
        )
        return {'ok': True, 'position': _serialize_position(pos)}

    raise ValueError(f"Неизвестный MCP tool: {name}")


def handle_rpc(req: dict, username: str | None = None) -> dict | None:
    method = req.get('method')
    req_id = req.get('id')
    params = req.get('params') or {}

    if method == 'notifications/initialized':
        return None
    if method == 'initialize':
        return {
            'jsonrpc': '2.0',
            'id': req_id,
            'result': {
                'protocolVersion': '2024-11-05',
                'capabilities': {'tools': {}},
                'serverInfo': {'name': 'nautilus-mcp', 'version': '1.0.0'},
            },
        }
    if method == 'tools/list':
        return {'jsonrpc': '2.0', 'id': req_id, 'result': {'tools': TOOLS}}
    if method == 'tools/call':
        tool_name = params.get('name', '')
        tool_args = params.get('arguments') or {}
        try:
            data = call_tool(tool_name, tool_args, username=username)
            return {
                'jsonrpc': '2.0',
                'id': req_id,
                'result': {'content': [{'type': 'text', 'text': json.dumps(data, ensure_ascii=False)}]},
            }
        except Exception as exc:
            return {
                'jsonrpc': '2.0',
                'id': req_id,
                'result': {
                    'isError': True,
                    'content': [{'type': 'text', 'text': f"Error: {exc}"}],
                },
            }
    return {
        'jsonrpc': '2.0',
        'id': req_id,
        'error': {'code': -32601, 'message': f"Method not found: {method}"},
    }


def main():
    parser = argparse.ArgumentParser(description='Nautilus MCP stdio server')
    parser.add_argument('--user', default=None, help='Django username to scope tools to')
    args = parser.parse_args()

    # Windows: cp1251 в stdout ломает JSON с кириллицей и не-ASCII символами
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            continue
        resp = handle_rpc(req, username=args.user)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + '\n')
            sys.stdout.flush()


if __name__ == '__main__':
    main()
