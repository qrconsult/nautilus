"""Full-featured interactive AI Trading Advisor with multi-provider routing (Hermes CLI, OpenCode CLI, OpenAI-compat/Ollama, Gemini, Anthropic, Quant Local)."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from django.conf import settings

from apps.accounts.models import SystemGlobalSettings, UserTradingProfile
from apps.decision.arbiter import SignalArbiter
from apps.decision.influencer_context import InfluencerContextService
from apps.decision.rag import KnowledgeRAGService
from apps.execution.models import Position, TradeProposal
from apps.exchanges.models import TradingPair
from apps.market_data.indicators import compute_chart_payload
from apps.strategies.studio import StrategyStudioService

logger = logging.getLogger(__name__)

ALLOWED_BACKENDS = (
    'quant_local',
    'hermes_cli',
    'opencode_cli',
    'openai_compat',
    'google',
    'anthropic',
)

DEFAULT_ADVISOR_CONFIG = {
    'backend': 'quant_local',
    'model': '',
    'base_url': '',
    'api_key': '',
    'system_prompt': (
        'Ты — персональный квантовый трейдинг-ассистент Nautilus. '
        'Опирайся строго на переданные живые свечи, индикаторы, стратегию, позиции и материалы RAG. '
        'Отвечай по делу, структурно, на русском языке, с чёткими уровнями риска и отмены сценария.'
    ),
    'attach_market_context': True,
}


def _history_path() -> Path:
    return Path(settings.BASE_DIR) / 'memory' / 'knowledge' / 'advisor_history.json'


def _config_path() -> Path:
    return Path(settings.BASE_DIR) / 'memory' / 'knowledge' / 'advisor_config.json'


def _detect_pair_from_question(question: str, pairs, fallback_pair: TradingPair | None) -> TradingPair | None:
    q_up = str(question or '').upper()
    for p in pairs:
        base = (p.base_asset or p.symbol.split('/')[0]).upper()
        if base and re.search(rf'\b{re.escape(base)}\b', q_up):
            return p
    return fallback_pair or pairs.first()


def _call_openai_compat(base_url: str, api_key: str, model: str, messages: list[dict]) -> str:
    url = base_url.rstrip('/') + '/chat/completions'
    payload = json.dumps({
        'model': model or 'gpt-4o-mini',
        'messages': messages,
        'temperature': 0.3,
    }).encode('utf-8')
    headers = {'Content-Type': 'application/json'}
    if api_key:
        headers['Authorization'] = f'Bearer {api_key}'
    req = urllib.request.Request(url, data=payload, headers=headers, method='POST')
    with urllib.request.urlopen(req, timeout=45) as resp:
        data = json.loads(resp.read().decode('utf-8'))
    choices = data.get('choices') or []
    if not choices:
        raise RuntimeError("Провайдер вернул пустой ответ.")
    return str(((choices[0].get('message') or {}).get('content')) or '').strip()


ANSI_RE = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07')


def _strip_ansi(text: str) -> str:
    return ANSI_RE.sub('', str(text or '')).strip()


def _call_hermes_cli(prompt: str, model: str = '', base_url: str = '') -> str:
    hermes_bin = shutil.which('hermes')
    if not hermes_bin:
        raise RuntimeError("CLI 'hermes' не найден в PATH.")
    with tempfile.NamedTemporaryFile('w', suffix='.md', delete=False, encoding='utf-8') as tf:
        tf.write(prompt)
        tmp_path = tf.name
    try:
        cmd = [hermes_bin, 'chat', '--query-file', tmp_path, '--oneshot', '-Q', '--in', str(settings.BASE_DIR)]
        if model:
            cmd.extend(['-m', model])
        if base_url and base_url.startswith('http'):
            cmd.extend(['--base-url', base_url])
        proc = subprocess.run(
            cmd, capture_output=True, text=True,
            encoding='utf-8', errors='replace', timeout=90,
        )
        out = _strip_ansi(proc.stdout)
        if proc.returncode != 0 or not out:
            err = _strip_ansi(proc.stderr) or out or f'пустой ответ (код {proc.returncode})'
            raise RuntimeError(f"Hermes CLI: {err[:280]}")
        return out
    finally:
        try:
            Path(tmp_path).unlink(missing_ok=True)
        except Exception:
            pass


def _call_opencode_cli(prompt: str, model: str = '') -> str:
    oc_bin = shutil.which('opencode')
    if not oc_bin:
        raise RuntimeError("CLI 'opencode' не найден в PATH.")
    with tempfile.NamedTemporaryFile('w', suffix='.md', delete=False, encoding='utf-8') as tf:
        tf.write(prompt)
        tmp_path = tf.name
    try:
        cmd = [oc_bin, 'run', '--auto', '--archived', '-f', tmp_path]
        if model:
            cmd.extend(['-m', model])
        cmd.append('Проанализируй приложенный файл с вопросом пользователя и живым контекстом терминала Nautilus и ответь по делу на русском языке.')
        proc = subprocess.run(
            cmd,
            cwd=str(settings.BASE_DIR),
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=90,
        )
        out = _strip_ansi(proc.stdout)
        if proc.returncode != 0 or not out:
            err = _strip_ansi(proc.stderr) or out
            if not err:
                err = f'вернул пустой ответ (код {proc.returncode}; проверьте имя модели)'
            raise RuntimeError(f"OpenCode CLI: {err[:280]}")
        return out
    finally:
        try:
            Path(tmp_path).unlink(missing_ok=True)
        except Exception:
            pass


class NautilusAdvisorService:
    """Interactive multi-provider trading advisor with dialogue memory and Telegram support."""

    @classmethod
    def get_config(cls, mask_secret: bool = False) -> dict:
        cfg = dict(DEFAULT_ADVISOR_CONFIG)
        path = _config_path()
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding='utf-8'))
                if isinstance(raw, dict):
                    for k in DEFAULT_ADVISOR_CONFIG:
                        if k in raw:
                            cfg[k] = raw[k]
            except Exception:
                pass
        if cfg['backend'] not in ALLOWED_BACKENDS:
            cfg['backend'] = 'quant_local'
        if not cfg.get('api_key'):
            from apps.decision.models import AdvisorCredential

            cfg['api_key'] = AdvisorCredential.get_key()
        env_key = os.getenv('NAUTILUS_ADVISOR_API_KEY', '')
        if env_key:
            cfg['api_key'] = env_key
        if mask_secret:
            out = dict(cfg)
            out['has_api_key'] = bool(cfg.get('api_key'))
            out['api_key'] = ''
            out['hermes_installed'] = bool(shutil.which('hermes'))
            out['opencode_installed'] = bool(shutil.which('opencode'))
            return out
        return cfg

    @classmethod
    def save_config(cls, patch: dict) -> dict:
        cur = cls.get_config(mask_secret=False)
        if 'backend' in patch and patch['backend'] in ALLOWED_BACKENDS:
            cur['backend'] = patch['backend']
        if 'model' in patch:
            cur['model'] = str(patch['model'] or '').strip()[:120]
        if 'base_url' in patch:
            cur['base_url'] = str(patch['base_url'] or '').strip()[:240]
        if 'system_prompt' in patch:
            cur['system_prompt'] = str(patch['system_prompt'] or '').strip()[:2000]
        if 'attach_market_context' in patch:
            cur['attach_market_context'] = bool(patch['attach_market_context'])
        if 'api_key' in patch and str(patch['api_key'] or '').strip():
            cur['api_key'] = str(patch['api_key']).strip()
        if patch.get('clear_api_key'):
            cur['api_key'] = ''

        if 'api_key' in patch or patch.get('clear_api_key'):
            from apps.decision.models import AdvisorCredential

            AdvisorCredential.set_key(cur.get('api_key', ''))

        path = _config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        file_cfg = dict(cur)
        file_cfg['api_key'] = ''
        path.write_text(json.dumps(file_cfg, ensure_ascii=False, indent=2), encoding='utf-8')
        return cls.get_config(mask_secret=True)

    @classmethod
    def check_connection(cls, backend: str) -> dict:
        """Проверить доступность провайдера без платной генерации."""
        if backend not in ALLOWED_BACKENDS:
            return {'ok': False, 'detail': f'Неизвестный бэкенд: {backend}'}
        if backend == 'quant_local':
            return {'ok': True, 'detail': 'Локальный разбор доступен без ключей.'}
        if backend in ('hermes_cli', 'opencode_cli'):
            binary = 'hermes' if backend == 'hermes_cli' else 'opencode'
            if not shutil.which(binary):
                return {'ok': False, 'detail': f'CLI {binary} не найден в PATH.'}
            return {'ok': True, 'detail': f'CLI {binary} найден.'}
        cfg = cls.get_config(mask_secret=False)
        key = cfg.get('api_key') or ''
        if backend == 'openai_compat':
            if not key:
                return {'ok': False, 'detail': 'API-ключ не задан.'}
            return {'ok': True, 'detail': 'Ключ задан; тестовая генерация не выполнялась.'}
        if backend in ('google', 'anthropic'):
            if not key and not os.getenv('GEMINI_API_KEY' if backend == 'google' else 'ANTHROPIC_API_KEY'):
                return {'ok': False, 'detail': 'API-ключ не задан.'}
            return {'ok': True, 'detail': 'Ключ задан; тестовая генерация не выполнялась.'}
        return {'ok': True, 'detail': 'Проверка не требует ключа.'}

    @classmethod
    def get_history(cls, limit: int = 30) -> list[dict]:
        path = _history_path()
        if not path.exists():
            return []
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            return data[-limit:] if isinstance(data, list) else []
        except Exception:
            return []

    @classmethod
    def _append_history(cls, entry: dict) -> None:
        path = _history_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        hist = cls.get_history(limit=40)
        hist.append(entry)
        path.write_text(json.dumps(hist[-40:], ensure_ascii=False, indent=2), encoding='utf-8')

    @classmethod
    def clear_history(cls) -> None:
        path = _history_path()
        if path.exists():
            path.write_text('[]', encoding='utf-8')

    @classmethod
    def _build_market_context(cls, q: str, account, symbol: str | None, tf: str) -> dict:
        pairs = TradingPair.objects.filter(exchange=account, is_active=True).order_by('symbol')
        selected = pairs.filter(symbol=symbol).first() if symbol else pairs.first()
        pair = _detect_pair_from_question(q, pairs, selected)

        tech_lines = []
        studio_live = None
        arbiter = None
        pair_symbol = pair.symbol if pair else '—'

        fundamentals = None
        macro_analogs = None
        try:
            from apps.decision.fundamentals import FundamentalRegimeService

            fundamentals = FundamentalRegimeService.get_snapshot()
        except Exception as exc:
            logger.debug("Advisor fundamental snapshot unavailable: %s", exc)

        if pair is not None:
            payload = compute_chart_payload(
                pair,
                timeframe=tf,
                indicator_keys=('ema20', 'ema50', 'ema200', 'triple_supertrend', 'rsi14', 'wavetrend'),
                limit=260,
                fetch_if_missing=False,
            )
            candles = payload.get('candles') or []
            last_close = candles[-1]['close'] if candles else None
            mark = payload.get('mark_price') or last_close
            overlays = payload.get('overlays') or {}
            subpanes = payload.get('subpanes') or {}

            ema200 = overlays.get('ema200', [])[-1]['value'] if overlays.get('ema200') else None
            rsi14 = subpanes.get('rsi14', [])[-1]['value'] if subpanes.get('rsi14') else None
            st_bull = sum(
                1 for k in ('st_1', 'st_2', 'st_3')
                if overlays.get(k) and overlays[k][-1].get('color') == '#26a69a'
            )
            st_bear = sum(
                1 for k in ('st_1', 'st_2', 'st_3')
                if overlays.get(k) and overlays[k][-1].get('color') == '#ef5350'
            )

            tech_lines.append(
                f"Инструмент: {pair.symbol} ({tf}) · Цена: {mark if mark is not None else 'нет данных'} · Свечей: {len(candles)}"
            )
            if ema200 is not None and last_close is not None:
                trend_dir = 'выше EMA200 (бычий)' if last_close > ema200 else 'ниже EMA200 (медвежий)'
                tech_lines.append(f"Тренд: {trend_dir} (EMA200={ema200:.2f})")
            if st_bull or st_bear:
                tech_lines.append(f"Triple SuperTrend: {st_bull}↑ / {st_bear}↓")
            if rsi14 is not None:
                tech_lines.append(f"RSI(14): {rsi14:.1f}")

            strategies = StrategyStudioService.list_strategies()
            active_strat = next((s for s in strategies if s.get('active')), strategies[0])
            studio_live = StrategyStudioService.evaluate_live(active_strat, pair)
            tech_lines.append(
                f"Стратегия «{active_strat['name']}»: {studio_live['action']} "
                f"(LONG {studio_live['long_votes']} / SHORT {studio_live['short_votes']})"
            )
            arbiter = SignalArbiter.evaluate(
                {'action': studio_live['action'], 'pair': pair.symbol, 'metrics': {}},
                fundamental_snapshot=fundamentals,
            )

            try:
                from apps.market_data.patterns import compute_forecast_cone, detect_chart_patterns

                if candles:
                    figs = detect_chart_patterns(candles)
                    if figs:
                        fig_desc = '; '.join(
                            f"{f['label']} ({f['status']}, цель {f['target_price']}, отмена {f['invalidation_price']})"
                            for f in figs
                        )
                        tech_lines.append(f"Графические фигуры: {fig_desc}")
                    cone = compute_forecast_cone(pair, candles, timeframe=tf)
                    if cone.get('available') and cone.get('summary_line'):
                        tech_lines.append(cone['summary_line'])
            except Exception as exc:
                logger.debug("Advisor patterns/cone unavailable for %s: %s", pair.symbol, exc)

            try:
                from apps.decision.historical_stats import HistoricalStatsService
                from apps.market_data.models import DerivativesMetric

                latest_metric = DerivativesMetric.objects.filter(pair=pair).order_by('-timestamp').first()
                fr_pct = float(latest_metric.funding_rate * 100) if latest_metric else None
                probe_action = studio_live['action'] if studio_live['action'] in ('LONG', 'SHORT') else (
                    'LONG' if studio_live['long_votes'] >= studio_live['short_votes'] else 'SHORT'
                )
                hist = HistoricalStatsService.compute_setup_base_rates(
                    pair, action=probe_action, funding_rate_pct=fr_pct, timeframe=tf,
                )
                if hist.get('available') and hist.get('summary_line'):
                    tech_lines.append(hist['summary_line'])
            except Exception as exc:
                logger.debug("Advisor historical stats unavailable for %s: %s", pair.symbol, exc)

            try:
                from apps.decision.macro_analogs import MacroAnalogService

                macro_analogs = MacroAnalogService.find_similar_regimes(pair)
            except Exception as exc:
                logger.debug("Advisor macro analogs unavailable for %s: %s", pair.symbol, exc)

        open_positions = list(Position.objects.filter(account=account, status='OPEN').select_related('pair'))
        pending = list(TradeProposal.objects.filter(account=account, status='PENDING').select_related('pair'))
        pos_summary = (
            ', '.join(f"{p.side} {p.pair.symbol} @ {p.entry_price} (стоп {p.stop_loss_price})" for p in open_positions)
            if open_positions else 'нет открытых позиций'
        )

        bases = list(pairs.values_list('base_asset', flat=True))
        intel = InfluencerContextService.get_multi_source_context(limit=20, watchlist_bases=bases or None)
        rag_query = f"{pair.base_asset if pair else ''} {q}".strip()
        rag = KnowledgeRAGService.search(
            rag_query, limit=4, user=getattr(account, 'user', None),
        )
        rag_hits = rag.get('results') or []

        facts_lines = [
            *tech_lines,
            f"Открытые позиции: {pos_summary} · Ожидающих сигналов: {len(pending)}",
            f"Консенсус источников: {intel.get('summary_line', 'нет данных')}",
        ]
        if fundamentals and fundamentals.get('available') and fundamentals.get('summary_line'):
            facts_lines.append(f"Фундаментальный режим: {fundamentals['summary_line']}")
        if macro_analogs and macro_analogs.get('available') and macro_analogs.get('summary_line'):
            facts_lines.append(macro_analogs['summary_line'])
        if arbiter:
            facts_lines.append(f"ИИ-Арбитр (RAG): {arbiter['label']} — {'; '.join(arbiter.get('reasons') or [])}")
        if rag_hits:
            facts_lines.append("Релевантные материалы RAG:")
            for h in rag_hits[:3]:
                facts_lines.append(f"  - [{h['source']}] {h['title']}: {h['snippet'][:160]}")

        return {
            'pair_symbol': pair_symbol,
            'pair': pair,
            'tech_lines': tech_lines,
            'pos_summary': pos_summary,
            'intel': intel,
            'fundamentals': fundamentals,
            'macro_analogs': macro_analogs,
            'arbiter': arbiter,
            'studio_live': studio_live,
            'rag_hits': rag_hits,
            'facts_text': '\n'.join(facts_lines),
        }

    @classmethod
    def ask(
        cls,
        question: str,
        account,
        symbol: str | None = None,
        timeframe: str = '4h',
        user_profile: UserTradingProfile | None = None,
        save_history: bool = True,
    ) -> dict:
        q = str(question or '').strip()
        if not q:
            raise ValueError("Введите сообщение для советника.")
        tf = timeframe if timeframe in ('15m', '1h', '4h', '1d') else '4h'

        cfg = cls.get_config(mask_secret=False)
        ctx = cls._build_market_context(q, account, symbol, tf)
        backend = cfg['backend']
        sys_prompt = cfg.get('system_prompt') or DEFAULT_ADVISOR_CONFIG['system_prompt']

        # Build multi-turn history messages (last 4 turns)
        recent = cls.get_history(limit=4)
        messages = [{'role': 'system', 'content': sys_prompt}]
        for prev in recent:
            if prev.get('question'):
                messages.append({'role': 'user', 'content': str(prev['question'])})
            if prev.get('answer'):
                messages.append({'role': 'assistant', 'content': str(prev['answer'])[:800]})

        user_msg = (
            f"{q}\n\n[Живой контекст терминала Nautilus]\n{ctx['facts_text']}"
            if cfg.get('attach_market_context', True) else q
        )
        messages.append({'role': 'user', 'content': user_msg})

        answer = None
        used_mode = backend
        error_note = None

        try:
            if backend == 'hermes_cli':
                answer = _call_hermes_cli(
                    f"{sys_prompt}\n\n{user_msg}",
                    model=cfg.get('model', ''),
                    base_url=cfg.get('base_url', ''),
                )
            elif backend == 'opencode_cli':
                answer = _call_opencode_cli(
                    f"{sys_prompt}\n\n{user_msg}",
                    model=cfg.get('model', ''),
                )
            elif backend == 'openai_compat':
                key = cfg.get('api_key') or os.getenv('OPENAI_API_KEY') or ''
                answer = _call_openai_compat(
                    cfg.get('base_url') or 'https://api.openai.com/v1',
                    key,
                    cfg.get('model') or 'gpt-4o-mini',
                    messages,
                )
            elif backend == 'google':
                from google import genai
                key = cfg.get('api_key') or (user_profile.custom_api_key if user_profile else '') or os.getenv('GEMINI_API_KEY')
                if not key:
                    raise RuntimeError("Не указан API-ключ Google Gemini.")
                client = genai.Client(api_key=key)
                resp = client.models.generate_content(
                    model=cfg.get('model') or 'gemini-2.5-flash',
                    contents=user_msg,
                    config={'system_instruction': sys_prompt},
                )
                answer = (resp.text or '').strip()
            elif backend == 'anthropic':
                from anthropic import Anthropic
                key = cfg.get('api_key') or (user_profile.custom_api_key if user_profile else '') or os.getenv('ANTHROPIC_API_KEY')
                if not key:
                    raise RuntimeError("Не указан API-ключ Anthropic.")
                client = Anthropic(api_key=key)
                msg = client.messages.create(
                    model=cfg.get('model') or 'claude-3-5-haiku-20241022',
                    max_tokens=800,
                    system=sys_prompt,
                    messages=[m for m in messages if m['role'] != 'system'],
                )
                answer = (msg.content[0].text or '').strip()
        except Exception as exc:
            error_note = str(exc)
            logger.warning("Advisor provider %s failed: %s", backend, exc)

        if not answer:
            used_mode = 'quant_local'
            from apps.decision.trade_card import build_trade_decision_card
            from apps.market_data.bootstrap_pool import get_pair_market_snapshot
            from apps.risk.services import RiskManager

            snap = get_pair_market_snapshot(ctx.get('pair'))
            policy = RiskManager.get_active_policy()
            card = build_trade_decision_card(
                ctx.get('pair'), account, policy, ctx.get('studio_live'), ctx.get('arbiter'), snap,
            )
            plan = card['plan']
            prefix = f"[Провайдер {backend} недоступен: {error_note} — переключено на локальный разбор]\n\n" if error_note else ""
            lines = [
                f"1. Рынок ({ctx['pair_symbol']} · {tf}):",
                *(f"   • {line}" for line in (ctx['tech_lines'] or ['Нет свежих свечей по паре — обновите данные в Терминале.'])),
            ]
            if snap.get('change_24h_pct') is not None:
                lines.append(f"   • Изменение 24ч: {snap['change_24h_pct']:+.2f}% · Funding: {snap.get('funding_pct') or 0:+.4f}%")
            lines.append(f"\n2. Вердикт: {card['verdict_label']} ({card['verdict']})")
            lines.append(f"   • {card['summary']}")
            if plan.get('entry') and plan.get('stop_loss'):
                tag = ' (ориентир)' if plan.get('preview') else ''
                lines.append(
                    f"\n3. План сделки{tag}: вход {plan['entry']} · стоп {plan['stop_loss']} "
                    f"({plan['stop_pct']}%) · TP1 {plan['tp1']} / TP2 {plan['tp2']}"
                )
                if plan.get('size_usd'):
                    lines.append(
                        f"   • Расчёт лота (риск ${plan['risk_usd']}): ${plan['size_usd']} ({plan['qty']} монет)"
                    )
            base_key = (ctx['pair'].base_asset.upper() if ctx.get('pair') else 'BTC')
            ctx_lvls = ((ctx['intel'].get('contextual_levels') or {}).get(base_key) or [])[:3]
            lines.append(f"\n4. Контекст и позиции:")
            lines.append(f"   • Позиции: {ctx['pos_summary']}")
            lines.append(f"   • Фон источников: {ctx['intel'].get('bias_label', '—')} ({ctx['intel'].get('channel', '—')})")
            for lv in ctx_lvls:
                lines.append(f"   • Уровень ${lv['price']:,} ({lv['role_label']}, {lv['source']}): {lv['quote'][:90]}")
            answer = prefix + '\n'.join(lines)

        quality = None
        if ctx.get('pair'):
            try:
                from apps.market_data.quality import DataQualityChecker

                quality = DataQualityChecker.check_pair(ctx['pair'], tf, lookback=100)
            except Exception as exc:
                logger.warning("Advisor quality context unavailable: %s", exc)
        score = 0.4
        if ctx['rag_hits']:
            score += 0.2
        if quality and quality.get('ok'):
            score += 0.2
        if ctx['arbiter'] and ctx['arbiter'].get('verdict') not in (None, 'HOLD'):
            score += 0.2
        confidence = 'high' if score >= 0.8 else ('medium' if score >= 0.6 else 'low')

        entry = {
            'verdict': (ctx['studio_live'] or {}).get('action', 'HOLD'),
            'risk_level': (ctx['arbiter'] or {}).get('risk_level', 'LOW'),
            'confidence': confidence,
            'sources': [
                {'title': h.get('title', ''), 'source': h.get('source', ''), 'date': h.get('date', '')}
                for h in ctx['rag_hits'][:4]
            ],
            'gates': {
                'quality_ok': bool(quality and quality.get('ok')),
                'research_allowed': bool((ctx['arbiter'] or {}).get('verdict') not in (None, 'HOLD')),
            },
            'timestamp': datetime.now(timezone.utc).isoformat(),
            'question': q,
            'symbol': ctx['pair_symbol'],
            'timeframe': tf,
            'mode': used_mode,
            'answer': answer,
            'arbiter': ctx['arbiter'],
            'studio_live': ctx['studio_live'],
            'rag_hits': [
                {'title': h['title'], 'source': h['source'], 'date': h['date'], 'url': h['url']}
                for h in ctx['rag_hits'][:4]
            ],
        }
        if save_history:
            cls._append_history(entry)
        return entry
