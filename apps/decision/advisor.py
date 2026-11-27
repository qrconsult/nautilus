"""Full-featured interactive AI Trading Advisor with multi-provider routing (Hermes CLI, OpenCode CLI, OpenAI-compat/Ollama, Gemini, Anthropic, Quant Local)."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.request
import uuid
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

ALLOWED_EFFORT_LEVELS = ('low', 'medium', 'high')

DEFAULT_ADVISOR_CONFIG = {
    'backend': 'quant_local',
    'model': '',
    'base_url': '',
    'api_key': '',
    'reasoning_effort': 'medium',
    'show_reasoning': True,
    'system_prompt': (
        'Ты — персональный квантовый трейдинг-ассистент Nautilus. '
        'Опирайся строго на переданные живые свечи, индикаторы, стратегию, позиции и материалы RAG. '
        'Отвечай по делу, структурно, на русском языке, с чёткими уровнями риска и отмены сценария.'
    ),
    'attach_market_context': True,
}


def _history_path() -> Path:
    return Path(settings.BASE_DIR) / 'memory' / 'knowledge' / 'advisor_history.json'


def _chats_path(user=None) -> Path:
    base_dir = _history_path().parent
    uid = getattr(user, 'id', None)
    if uid is not None:
        return base_dir / f'advisor_chats_u{uid}.json'
    return base_dir / 'advisor_chats.json'


def _config_path() -> Path:
    return Path(settings.BASE_DIR) / 'memory' / 'knowledge' / 'advisor_config.json'


def _detect_pair_from_question(
    question: str,
    pairs,
    fallback_pair: TradingPair | None,
    allow_first_fallback: bool = True,
) -> TradingPair | None:
    q_up = str(question or '').upper()
    for p in pairs:
        base = (p.base_asset or p.symbol.split('/')[0]).upper()
        if base and re.search(rf'\b{re.escape(base)}\b', q_up):
            return p
    if fallback_pair is not None:
        return fallback_pair
    return pairs.first() if allow_first_fallback else None


def _fmt_price(val: float | None) -> str:
    """Format asset price keeping significant digits for sub-$1 coins."""
    if val is None:
        return 'н/д'
    v = float(val)
    av = abs(v)
    if av >= 100.0:
        return f"${v:,.2f}"
    if av >= 1.0:
        return f"${v:,.4f}".rstrip('0').rstrip('.')
    if av >= 0.01:
        return f"${v:,.5f}".rstrip('0').rstrip('.')
    return f"${v:,.6f}".rstrip('0').rstrip('.')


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
    msg_obj = choices[0].get('message') or {}
    content = str(msg_obj.get('content') or '').strip()
    reasoning_raw = str(msg_obj.get('reasoning_content') or msg_obj.get('reasoning') or '').strip()
    if reasoning_raw and '<think>' not in content:
        return f"<think>\n{reasoning_raw}\n</think>\n{content}".strip()
    return content


_THINK_TAG_RE = re.compile(r'<(think|thinking|reasoning)\b[^>]*>(.*?)</\1>', re.IGNORECASE | re.DOTALL)


def _extract_reasoning_and_answer(raw_text: str) -> tuple[str, str]:
    """Split <think>/<thinking>/<reasoning> blocks from visible Markdown answer."""
    text = str(raw_text or '').strip()
    if not text:
        return '', ''
    parts: list[str] = []

    def _collect(match: re.Match) -> str:
        inner = match.group(2).strip()
        if inner:
            parts.append(inner)
        return ''

    cleaned = _THINK_TAG_RE.sub(_collect, text).strip()
    if not cleaned and parts:
        # Never swallow entire answer if the model wrapped everything inside <think>
        cleaned = parts[-1]
    return '\n\n'.join(parts).strip(), cleaned


def _effort_prompt_suffix(effort: str, show_reasoning: bool) -> str:
    effort_notes = {
        'low': 'Режим усилия LOW: дай короткий, ёмкий ответ по сути (3–6 строк или компактная таблица) без лишней воды.',
        'medium': 'Режим усилия MEDIUM: сбалансированный структурный разбор — тренд, индикаторы, стратегия, RAG и риск-уровни.',
        'high': (
            'Режим усилия HIGH: глубокий многофакторный аудит — проверь конфлюэнс индикаторов, свечи OHLC, '
            'отклик стратегии, сентимент и заголовки RAG, макро-режим и альтернативный сценарий отмены.'
        ),
    }
    note = effort_notes.get(effort, effort_notes['medium'])
    if show_reasoning:
        note += ' Перед итоговым ответом кратко зафиксируй цепочку рассуждений внутри <think>...</think>.'
    return note


def _build_analytical_reasoning(ctx: dict, effort: str, backend: str) -> str:
    """Deterministic reasoning trace built from terminal telemetry, strategy state, macro & RAG."""
    lines = [
        f"1. Режим разбора: {ctx.get('pair_symbol', '—')} · усилие={effort} · движок={backend}.",
    ]
    tech = ctx.get('tech_lines') or []
    head_tech = [ln for ln in tech if not ln.startswith('  - ')]
    pair_rows = [ln for ln in tech if ln.startswith('  - ')]
    if head_tech:
        lines.append("2. Параметры и сводка техники: " + ' | '.join(head_tech[:4]))
    if pair_rows:
        lines.append(f"3. Проверено активных инструментов по БД (свечи + EMA200 + SuperTrend + RSI + стратегия): {len(pair_rows)} шт.")
    intel = ctx.get('intel') or {}
    if intel.get('summary_line'):
        lines.append(f"4. RAG-консенсус: {intel['summary_line']}")
    fundamentals = ctx.get('fundamentals') or {}
    if fundamentals.get('summary_line'):
        lines.append(f"5. Фундаментал: {fundamentals['summary_line']}")
    if ctx.get('arbiter'):
        lines.append(f"6. ИИ-Арбитр: {ctx['arbiter'].get('label')} ({ctx['arbiter'].get('verdict')})")
    if ctx.get('rag_hits'):
        src_list = ', '.join(dict.fromkeys(str(h.get('source') or '') for h in ctx['rag_hits'][:5] if h.get('source')))
        lines.append(f"7. Использованы источники RAG: {src_list}")
    return '\n'.join(lines)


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
        if 'reasoning_effort' in patch:
            eff = str(patch.get('reasoning_effort') or 'medium').strip().lower()
            cur['reasoning_effort'] = eff if eff in ALLOWED_EFFORT_LEVELS else 'medium'
        if 'show_reasoning' in patch:
            cur['show_reasoning'] = bool(patch['show_reasoning'])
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
    def _load_chats_raw(cls, user=None) -> list[dict]:
        path = _chats_path(user=user)
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding='utf-8'))
                if isinstance(raw, list) and raw:
                    return raw
            except Exception:
                pass
        legacy = _history_path()
        legacy_msgs: list[dict] = []
        if legacy.exists():
            try:
                data = json.loads(legacy.read_text(encoding='utf-8'))
                if isinstance(data, list):
                    legacy_msgs = data[-60:]
            except Exception:
                legacy_msgs = []
        now_iso = datetime.now(timezone.utc).isoformat()
        first_title = 'Основной чат'
        if legacy_msgs and legacy_msgs[0].get('question'):
            first_title = str(legacy_msgs[0]['question']).strip()[:44] or first_title
        return [{
            'id': 'default',
            'title': first_title,
            'created_at': now_iso,
            'updated_at': (legacy_msgs[-1].get('timestamp') if legacy_msgs else now_iso) or now_iso,
            'messages': legacy_msgs,
        }]

    @classmethod
    def _save_chats_raw(cls, chats: list[dict], user=None) -> None:
        path = _chats_path(user=user)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(chats, ensure_ascii=False, indent=2), encoding='utf-8')

    @staticmethod
    def _summarize_chat(chat: dict) -> dict:
        msgs = chat.get('messages') or []
        last_msg = msgs[-1] if msgs else {}
        preview = str(last_msg.get('question') or last_msg.get('answer') or '').strip()[:64]
        return {
            'id': str(chat.get('id') or 'default'),
            'title': str(chat.get('title') or 'Новый чат'),
            'created_at': chat.get('created_at') or '',
            'updated_at': chat.get('updated_at') or chat.get('created_at') or '',
            'message_count': len(msgs),
            'preview': preview,
        }

    @classmethod
    def list_chats(cls, user=None) -> list[dict]:
        chats = cls._load_chats_raw(user=user)
        chats_sorted = sorted(
            chats,
            key=lambda c: str(c.get('updated_at') or c.get('created_at') or ''),
            reverse=True,
        )
        return [cls._summarize_chat(c) for c in chats_sorted]

    @classmethod
    def get_chat(cls, chat_id: str | None = None, limit: int = 50, user=None) -> dict:
        chats = cls._load_chats_raw(user=user)
        target = None
        if chat_id:
            target = next((c for c in chats if c.get('id') == chat_id), None)
        if target is None:
            chats_sorted = sorted(
                chats,
                key=lambda c: str(c.get('updated_at') or c.get('created_at') or ''),
                reverse=True,
            )
            target = chats_sorted[0]
        msgs = list(target.get('messages') or [])[-limit:]
        return {**cls._summarize_chat(target), 'messages': msgs}

    @classmethod
    def create_chat(cls, title: str = '', user=None) -> dict:
        chats = cls._load_chats_raw(user=user)
        now_iso = datetime.now(timezone.utc).isoformat()
        clean_title = str(title or '').strip()[:60] or 'Новый чат'
        chat = {
            'id': f'chat_{uuid.uuid4().hex[:10]}',
            'title': clean_title,
            'created_at': now_iso,
            'updated_at': now_iso,
            'messages': [],
        }
        chats.insert(0, chat)
        cls._save_chats_raw(chats[:30], user=user)
        return {**cls._summarize_chat(chat), 'messages': []}

    @classmethod
    def rename_chat(cls, chat_id: str, title: str, user=None) -> dict:
        clean_title = str(title or '').strip()[:60]
        if not clean_title:
            raise ValueError('Введите название чата.')
        chats = cls._load_chats_raw(user=user)
        target = next((c for c in chats if c.get('id') == chat_id), None)
        if target is None:
            raise ValueError('Чат не найден.')
        target['title'] = clean_title
        target['updated_at'] = datetime.now(timezone.utc).isoformat()
        cls._save_chats_raw(chats, user=user)
        return cls._summarize_chat(target)

    @classmethod
    def delete_chat(cls, chat_id: str, user=None) -> dict:
        chats = cls._load_chats_raw(user=user)
        remaining = [c for c in chats if c.get('id') != chat_id]
        if not remaining:
            now_iso = datetime.now(timezone.utc).isoformat()
            remaining = [{
                'id': f'chat_{uuid.uuid4().hex[:10]}',
                'title': 'Новый чат',
                'created_at': now_iso,
                'updated_at': now_iso,
                'messages': [],
            }]
        cls._save_chats_raw(remaining, user=user)
        return cls.get_chat(chat_id=remaining[0]['id'], user=user)

    @classmethod
    def get_history(cls, limit: int = 30, chat_id: str | None = None, user=None) -> list[dict]:
        chat = cls.get_chat(chat_id=chat_id, limit=limit, user=user)
        return chat['messages']

    @classmethod
    def _append_history(cls, entry: dict, chat_id: str | None = None, user=None) -> str:
        chats = cls._load_chats_raw(user=user)
        target = None
        if chat_id:
            target = next((c for c in chats if c.get('id') == chat_id), None)
        if target is None:
            if chat_id:
                now_iso = datetime.now(timezone.utc).isoformat()
                target = {
                    'id': str(chat_id),
                    'title': 'Новый чат',
                    'created_at': now_iso,
                    'updated_at': now_iso,
                    'messages': [],
                }
                chats.insert(0, target)
            else:
                chats_sorted = sorted(
                    chats,
                    key=lambda c: str(c.get('updated_at') or c.get('created_at') or ''),
                    reverse=True,
                )
                target = chats_sorted[0]

        msgs = list(target.get('messages') or [])
        if not msgs and target.get('title') in ('Новый чат', 'Основной чат', ''):
            q_txt = str(entry.get('question') or '').strip()
            sym = str(entry.get('symbol') or '').split('/')[0].strip()
            prefix = f'{sym}: ' if sym and sym != 'ВСЕ' and sym not in q_txt.upper() else ''
            if q_txt:
                target['title'] = f'{prefix}{q_txt}'[:48]
        msgs.append(entry)
        target['messages'] = msgs[-60:]
        target['updated_at'] = entry.get('timestamp') or datetime.now(timezone.utc).isoformat()
        cls._save_chats_raw(chats[:30], user=user)

        if target.get('id') == 'default' and user is None:
            hist_path = _history_path()
            hist_path.parent.mkdir(parents=True, exist_ok=True)
            hist_path.write_text(json.dumps(target['messages'][-40:], ensure_ascii=False, indent=2), encoding='utf-8')
        return str(target['id'])

    @classmethod
    def clear_history(cls, chat_id: str | None = None, user=None) -> None:
        chats = cls._load_chats_raw(user=user)
        if chat_id:
            for c in chats:
                if c.get('id') == chat_id:
                    c['messages'] = []
                    c['updated_at'] = datetime.now(timezone.utc).isoformat()
            cls._save_chats_raw(chats, user=user)
        else:
            for c in chats:
                c['messages'] = []
            cls._save_chats_raw(chats, user=user)
            path = _history_path()
            if path.exists():
                path.write_text('[]', encoding='utf-8')

    @classmethod
    def delete_message(cls, chat_id: str | None, msg_id: str, user=None) -> dict:
        chats = cls._load_chats_raw(user=user)
        target = next((c for c in chats if c.get('id') == chat_id), None) if chat_id else (chats[0] if chats else None)
        if target is None:
            return cls.get_chat(chat_id=chat_id, user=user)
        mid = str(msg_id or '').strip()
        if mid:
            kept = []
            for idx, m in enumerate(target.get('messages') or []):
                cur_id = str(m.get('id') or m.get('timestamp') or idx)
                if cur_id != mid:
                    kept.append(m)
            target['messages'] = kept
            target['updated_at'] = datetime.now(timezone.utc).isoformat()
            cls._save_chats_raw(chats, user=user)
        return cls.get_chat(chat_id=target.get('id'), user=user)

    @classmethod
    def _build_market_context(cls, q: str, account, symbol: str | None, tf: str) -> dict:
        pairs = TradingPair.objects.filter(exchange=account, is_active=True).order_by('symbol')
        raw_sym = str(symbol or '').strip()
        explicit_all = raw_sym.upper() in ('ALL', 'ВСЕ', '*')
        selected = None if explicit_all else (pairs.filter(symbol=raw_sym).first() if raw_sym else pairs.first())
        pair = _detect_pair_from_question(q, pairs, selected, allow_first_fallback=not explicit_all)

        tech_lines = []
        studio_live = None
        arbiter = None
        pair_symbol = pair.symbol if pair else ('ВСЕ' if explicit_all else '—')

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
            if candles:
                recent_bars = candles[-5:]
                bar_parts = [
                    f"O={b['open']:.4g}/H={b['high']:.4g}/L={b['low']:.4g}/C={b['close']:.4g}"
                    for b in recent_bars
                ]
                tech_lines.append(f"Последние {len(recent_bars)} закрытых свечей ({tf} OHLC): " + " | ".join(bar_parts))

            from apps.strategies.resolver import evaluate_active_strategy

            gs = SystemGlobalSettings.get_settings()
            resolved_sig = evaluate_active_strategy(pair, account, global_settings=gs, timeframe=tf)
            sig_action = str(resolved_sig.get('action') or 'HOLD').upper()
            sig_label = str(resolved_sig.get('strategy_label') or gs.strategy_mode)
            lv = int(resolved_sig.get('long_votes') or 0)
            sv = int(resolved_sig.get('short_votes') or 0)
            votes_note = f" (LONG {lv} / SHORT {sv})" if (lv or sv) else ""
            tech_lines.append(
                f"Режим стратегии [{gs.strategy_mode}] → «{sig_label}» ({tf}): {sig_action}{votes_note}"
                + (f" — {resolved_sig['reason']}" if resolved_sig.get('reason') else '')
            )
            arbiter = SignalArbiter.evaluate(
                {'action': sig_action, 'pair': pair.symbol, 'strategy': resolved_sig.get('strategy', ''), 'metrics': resolved_sig.get('metrics') or {}},
                fundamental_snapshot=fundamentals,
                account=account,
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
                probe_action = sig_action if sig_action in ('LONG', 'SHORT') else (
                    'LONG' if lv >= sv else 'SHORT'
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
                sc_cone = MacroAnalogService.build_scenario_cone(pair, multi_factor=True)
                if sc_cone.get('available') and sc_cone.get('summary_line'):
                    tech_lines.append(sc_cone['summary_line'])
            except Exception as exc:
                logger.debug("Advisor macro analogs unavailable for %s: %s", pair.symbol, exc)
        elif explicit_all and pairs.exists():
            from apps.market_data.bootstrap_pool import LIQUID_PRIORITY_SYMBOLS
            from apps.strategies.resolver import evaluate_active_strategy
            from apps.market_data.models import DerivativesMetric

            gs = SystemGlobalSettings.get_settings()
            strategies = StrategyStudioService.list_strategies()
            active_studio = StrategyStudioService.get_active_strategy() or (strategies[0] if strategies else None)

            strat_param_notes = {
                'AUTO': 'автовыбор по ADX/Funding (TrendBreakout / VolatilitySqueeze / MeanReversion / TripleST / Moderate / FundingSqueeze)',
                'TRIPLE_SUPERTREND': 'Triple SuperTrend (10/1.0, 11/2.0, 12/3.0; вход на свече переключения всех 3 линий)',
                'MODERATE_TREND': 'EMA200 + 4h SuperTrend + 1h RSI(14) (<42 для LONG / >58 для SHORT)',
                'FUNDING_SQUEEZE': 'перегрев funding (FR >= +0.03% или <= -0.02%) + подтверждение OI',
                'TREND_BREAKOUT': 'пробой канала Donchian 20 + фильтр EMA200 (4h)',
                'VOLATILITY_SQUEEZE': 'выход из сжатия Bollinger/ATR + пробой Donchian (4h, трейлинг 1.0R)',
                'MEAN_REVERSION': 'возврат к среднему во флэте (ADX < 24, RSI/Bollinger)',
                'STUDIO_ACTIVE': 'активная пользовательская стратегия Strategy Studio',
                'CARRY_ONLY': 'только Carry Radar, направленные входы отключены',
            }
            mode_desc = strat_param_notes.get(gs.strategy_mode, gs.strategy_mode)
            tech_lines.append(
                f"Режим стратегии: {gs.strategy_mode} ({mode_desc}) · Исполнение: {gs.execution_mode}"
            )
            if active_studio:
                rules = active_studio.get('rules') or {}
                enabled_rules = []
                if rules.get('ema_trend', {}).get('enabled'):
                    enabled_rules.append(f"EMA({rules['ema_trend'].get('period', 200)})")
                if rules.get('supertrend', {}).get('enabled'):
                    st_r = rules['supertrend']
                    enabled_rules.append(f"ST({st_r.get('period', 11)},x{st_r.get('mult', 2.0)})")
                if rules.get('rsi', {}).get('enabled'):
                    rr = rules['rsi']
                    enabled_rules.append(f"RSI({rr.get('period', 14)}:{rr.get('oversold', 35)}/{rr.get('overbought', 65)})")
                if rules.get('donchian', {}).get('enabled'):
                    enabled_rules.append(f"Donchian({rules['donchian'].get('period', 20)})")
                if rules.get('bollinger', {}).get('enabled'):
                    bb = rules['bollinger']
                    enabled_rules.append(f"BB({bb.get('period', 20)},x{bb.get('std_mult', 2.0)})")
                if rules.get('wavetrend', {}).get('enabled'):
                    enabled_rules.append('WaveTrend')
                override_note = 'активна кастомная' if not active_studio.get('builtin', False) else 'пресет Studio'
                stop_desc = (
                    f"{active_studio.get('stop_atr_mult', 2.0)}*ATR"
                    if active_studio.get('stop_mode') == 'atr'
                    else f"{active_studio.get('stop_pct', 2.5)}%"
                )
                tech_lines.append(
                    f"Параметры Studio ({override_note}): «{active_studio.get('name', '—')}» "
                    f"TF={active_studio.get('timeframe', tf)} · min_votes={active_studio.get('min_votes', 2)} · "
                    f"SL={stop_desc}, TP={active_studio.get('take_profit_r', 0)}R, Trail={active_studio.get('trailing_step_r', 1.0)}R · "
                    f"правила: {', '.join(enabled_rules) or 'по умолчанию'}"
                )

            prio_map = {sym: idx for idx, sym in enumerate(LIQUID_PRIORITY_SYMBOLS)}
            latest_metrics: dict[int, DerivativesMetric] = {}
            for m in DerivativesMetric.objects.filter(pair__in=pairs).order_by('-timestamp'):
                if m.pair_id not in latest_metrics:
                    latest_metrics[m.pair_id] = m
            raw_pair_list = sorted(pairs, key=lambda p_obj: (prio_map.get(p_obj.symbol, 999), p_obj.symbol))
            # Deduplicate spot/futures duplicates by base asset, preferring perpetual ':USDT' feeds
            pair_by_base: dict[str, TradingPair] = {}
            deduped_symbols: list[str] = []
            for p_obj in raw_pair_list:
                b_key = (p_obj.base_asset or p_obj.symbol.split('/')[0]).upper()
                existing_p = pair_by_base.get(b_key)
                if existing_p is None:
                    pair_by_base[b_key] = p_obj
                else:
                    if ':USDT' in p_obj.symbol and ':USDT' not in existing_p.symbol:
                        deduped_symbols.append(existing_p.symbol)
                        pair_by_base[b_key] = p_obj
                    else:
                        deduped_symbols.append(p_obj.symbol)
            pair_list = list(pair_by_base.values())

            all_pair_lines = []
            fallback_no_candle_lines = []
            excluded_no_candles = []
            quarantined_pairs = []
            ready_signals = []
            watch_candidates = []
            hot_funding = []
            now_utc = datetime.now(timezone.utc)
            tf_24h_bars = {'15m': 97, '1h': 25, '4h': 7, '12h': 3, '1d': 2}.get(tf, 7)

            for p_item in pair_list[:40]:
                base_sym = (p_item.base_asset or p_item.symbol.split('/')[0]).upper()
                m = latest_metrics.get(p_item.id)
                fr_fresh = bool(m and m.timestamp and (now_utc - m.timestamp).total_seconds() <= 8 * 3600)
                fr_pct = float(m.funding_rate * 100) if (m and m.funding_rate is not None and fr_fresh) else None

                ind_payload = compute_chart_payload(
                    p_item,
                    timeframe=tf,
                    indicator_keys=('ema200', 'triple_supertrend', 'rsi14'),
                    limit=220,
                    fetch_if_missing=False,
                )
                candles_p = ind_payload.get('candles') or []
                last_close = candles_p[-1]['close'] if candles_p else None
                mark_px = float(m.mark_price) if (m and m.mark_price is not None) else None
                px = last_close or mark_px or ind_payload.get('mark_price')
                overlays_p = ind_payload.get('overlays') or {}
                subpanes_p = ind_payload.get('subpanes') or {}
                ema200_v = overlays_p.get('ema200', [])[-1]['value'] if overlays_p.get('ema200') else None
                rsi_v = subpanes_p.get('rsi14', [])[-1]['value'] if subpanes_p.get('rsi14') else None
                st_b = sum(1 for k in ('st_1', 'st_2', 'st_3') if overlays_p.get(k) and overlays_p[k][-1].get('color') == '#26a69a')
                st_r = sum(1 for k in ('st_1', 'st_2', 'st_3') if overlays_p.get(k) and overlays_p[k][-1].get('color') == '#ef5350')

                try:
                    s_res = evaluate_active_strategy(p_item, account, global_settings=gs, timeframe=tf)
                    s_action = str(s_res.get('action') or 'HOLD').upper()
                    s_label = str(s_res.get('strategy_label') or gs.strategy_mode)
                    s_reason = ' '.join(str(s_res.get('reason') or '').split())[:72]
                except Exception as exc:
                    s_action, s_label, s_reason = 'HOLD', gs.strategy_mode, str(exc)[:60]

                is_quarantined = ('проверку качества' in s_reason.lower()) or (not candles_p)
                if not candles_p:
                    excluded_no_candles.append(p_item.symbol)
                    fallback_no_candle_lines.append(
                        f"  - {base_sym} {_fmt_price(px)} | свечи=0 | {s_label}: {s_action}"
                    )
                    continue
                if is_quarantined:
                    quarantined_pairs.append(f"{base_sym} ({s_reason})")

                if fr_pct is not None and (fr_pct >= 0.03 or fr_pct <= -0.02):
                    hot_funding.append(f"{base_sym} {fr_pct:+.4f}%")

                price_str = f"{base_sym} last={_fmt_price(last_close)}"
                if mark_px is not None and last_close and abs(mark_px - last_close) / last_close > 0.002:
                    price_str += f" (mark={_fmt_price(mark_px)})"
                parts = [price_str]
                parts.append(f"FR {fr_pct:+.3f}%" if fr_pct is not None else "FR н/д (устарел)")

                bars_24h = candles_p[-tf_24h_bars:] if len(candles_p) >= 2 else candles_p
                base_c = bars_24h[0]['close'] if bars_24h else None
                if base_c and last_close:
                    h24 = max(b['high'] for b in bars_24h)
                    l24 = min(b['low'] for b in bars_24h)
                    chg_pct = ((last_close - base_c) / base_c) * 100.0
                    parts.append(f"24ч {chg_pct:+.1f}% (H24={_fmt_price(h24)}/L24={_fmt_price(l24)})")

                if ema200_v and last_close:
                    dist_pct = ((last_close - ema200_v) / ema200_v) * 100.0
                    parts.append(f"{'>' if dist_pct >= 0 else '<'}EMA200 {dist_pct:+.1f}%")
                if st_b or st_r:
                    parts.append(f"ST {st_b}↑/{st_r}↓")
                if rsi_v is not None:
                    parts.append(f"RSI {rsi_v:.1f}" + (" [карантин]" if is_quarantined else ""))
                    if not is_quarantined and (rsi_v <= 38.0 or rsi_v >= 62.0):
                        watch_candidates.append(f"{base_sym} RSI={rsi_v:.1f}")
                strat_prefix = "[КАРАНТИН] " if is_quarantined else ""
                strat_part = f"{strat_prefix}{s_label}: {s_action}" + (f" ({s_reason})" if s_reason else '')
                parts.append(strat_part)
                all_pair_lines.append("  - " + " | ".join(parts))

                if not is_quarantined and s_action in ('LONG', 'SHORT'):
                    ready_signals.append(f"{s_action} {base_sym}")

            if not all_pair_lines and fallback_no_candle_lines:
                all_pair_lines = fallback_no_candle_lines
            tech_lines.append(
                f"Режим обзора: ВСЕ уникальные пары ({len(all_pair_lines)} с данными из {len(pair_list)} уник., "
                f"строк в БД {len(raw_pair_list)}, таймфрейм {tf})"
            )
            if deduped_symbols:
                tech_lines.append("Дедупликация дублей (предпочтён фьючерс :USDT): исключены " + ', '.join(deduped_symbols))
            if excluded_no_candles and all_pair_lines != fallback_no_candle_lines:
                tech_lines.append(f"Исключены без закрытых свечей {tf}: " + ', '.join(excluded_no_candles))
            if quarantined_pairs:
                tech_lines.append("Карантин quality-gate (исключены из входов и RSI-алертов): " + '; '.join(quarantined_pairs))
            tech_lines.append(
                "Готовые входы по стратегии: " + (', '.join(ready_signals) if ready_signals else 'нет (по всем валидным парам HOLD)')
            )
            if watch_candidates:
                rsi_note = 'активен MeanReversion' if gs.strategy_mode == 'MEAN_REVERSION' else 'справочно, вне активного MeanReversion'
                tech_lines.append(f"Пограничные значения RSI (<=38 / >=62, {rsi_note}): " + ', '.join(watch_candidates[:10]))
            if hot_funding:
                tech_lines.append("Перекосы funding: " + ", ".join(hot_funding))
            if all_pair_lines:
                tech_lines.append(f"Срез топ-пар и всех валидных инструментов ({len(all_pair_lines)} шт.):")
                tech_lines.extend(all_pair_lines)

        open_positions = list(Position.objects.filter(account=account, status='OPEN').select_related('pair'))
        pending = list(TradeProposal.objects.filter(account=account, status='PENDING').select_related('pair'))
        pos_summary = (
            ', '.join(f"{p.side} {p.pair.symbol} @ {p.entry_price} (стоп {p.stop_loss_price})" for p in open_positions)
            if open_positions else 'нет открытых позиций'
        )

        bases = list(pairs.values_list('base_asset', flat=True))
        user_obj = getattr(account, 'user', None)
        intel = InfluencerContextService.get_multi_source_context(
            limit=120, watchlist_bases=bases or None, user=user_obj,
        )
        rag_query = f"{pair.base_asset if pair else ''} {q}".strip()
        rag = KnowledgeRAGService.search(
            rag_query, limit=5, user=user_obj,
        )
        rag_hits = list(rag.get('results') or [])
        distinct_sources = {h.get('source') for h in rag_hits if h.get('source')}
        has_news = any(h.get('category') in ('news', 'geopolitics') for h in rag_hits)
        if pair is None and (len(distinct_sources) < 3 or not has_news):
            top_bases = [t['symbol'] for t in (intel.get('ticker_mentions') or [])[:3]] or bases[:3] or ['BTC', 'ETH', 'SOL']
            fallback_q = ' '.join([*top_bases, 'Bitcoin', 'ETH', 'Fed', 'рынок'])
            extra_hits = (KnowledgeRAGService.search(fallback_q, limit=8, user=user_obj).get('results') or [])
            # Interleave across distinct sources (1 per source first, then fill up to 5)
            merged_by_id: dict[str, dict] = {}
            for hit in [*rag_hits, *extra_hits]:
                hid = str(hit.get('id') or f"{hit.get('source')}:{hit.get('title')}")
                if hid not in merged_by_id:
                    merged_by_id[hid] = hit
            diversified: list[dict] = []
            overflow_hits: list[dict] = []
            seen_srcs: set[str] = set()
            for hit in merged_by_id.values():
                src_name = str(hit.get('source') or '')
                if src_name not in seen_srcs:
                    diversified.append(hit)
                    seen_srcs.add(src_name)
                else:
                    overflow_hits.append(hit)
            rag_hits = (diversified + overflow_hits)[:5]

        facts_lines = [
            *tech_lines,
            f"Открытые позиции: {pos_summary} · Ожидающих сигналов: {len(pending)}",
            f"Консенсус источников: {intel.get('summary_line', 'нет данных')}",
        ]
        sources_breakdown = intel.get('sources_breakdown') or []
        if sources_breakdown:
            sb_str = '; '.join(
                f"{s['name']} [{s.get('domain', 'crypto')}] ({s['doc_count']} док.: {s.get('bias_label') or s.get('bias', 'нейтрально')})"
                for s in sources_breakdown
            )
            facts_lines.append(f"Источники RAG (разбивка, {len(sources_breakdown)}): {sb_str}")
        ticker_mentions = intel.get('ticker_mentions') or []
        if ticker_mentions:
            uniq_bases_cnt = len({(b or '').upper() for b in bases if b})
            unmentioned_cnt = max(0, uniq_bases_cnt - len(ticker_mentions))
            tm_str = ', '.join(
                f"{t['symbol']} ({t['mentions']} — {t.get('bias_label') or t.get('bias', 'нейтрально')})"
                for t in ticker_mentions[:12]
            )
            no_rag_note = f" · по остальным {unmentioned_cnt} монетам упоминаний в RAG нет" if unmentioned_cnt else ""
            facts_lines.append(f"Упоминания и сентимент по монетам (RAG): {tm_str}{no_rag_note}")
        if fundamentals and fundamentals.get('available') and fundamentals.get('summary_line'):
            facts_lines.append(f"Фундаментальный режим: {fundamentals['summary_line']}")
        if macro_analogs and macro_analogs.get('available') and macro_analogs.get('summary_line'):
            facts_lines.append(macro_analogs['summary_line'])
        if arbiter:
            facts_lines.append(f"ИИ-Арбитр (RAG): {arbiter['label']} — {'; '.join(arbiter.get('reasons') or [])}")
        if rag_hits:
            facts_lines.append("Релевантные материалы RAG:")
            for h in rag_hits[:5]:
                date_part = f" | {h['date']}" if h.get('date') else ''
                facts_lines.append(f"  - [{h['source']}{date_part}] {h['title']}: {h['snippet'][:220]}")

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
        chat_id: str | None = None,
        user=None,
        reasoning_effort: str | None = None,
        show_reasoning: bool | None = None,
    ) -> dict:
        t0 = time.monotonic()
        q = str(question or '').strip()
        if not q:
            raise ValueError("Введите сообщение для советника.")
        tf = timeframe if timeframe in ('15m', '1h', '4h', '12h', '1d') else '4h'

        cfg = cls.get_config(mask_secret=False)
        effort_raw = str(reasoning_effort or cfg.get('reasoning_effort') or 'medium').strip().lower()
        effort = effort_raw if effort_raw in ALLOWED_EFFORT_LEVELS else 'medium'
        want_reasoning = bool(cfg.get('show_reasoning', True)) if show_reasoning is None else bool(show_reasoning)

        ctx = cls._build_market_context(q, account, symbol, tf)
        backend = cfg['backend']
        base_prompt = cfg.get('system_prompt') or DEFAULT_ADVISOR_CONFIG['system_prompt']
        sys_prompt = f"{base_prompt}\n{_effort_prompt_suffix(effort, want_reasoning)}".strip()

        # Build multi-turn history messages (last 4 turns from active chat)
        recent = cls.get_history(limit=4, chat_id=chat_id, user=user)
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
        max_tokens_by_effort = {'low': 600, 'medium': 1200, 'high': 2000}[effort]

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
                    config={'system_instruction': sys_prompt, 'max_output_tokens': max_tokens_by_effort},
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
                    max_tokens=max_tokens_by_effort,
                    system=sys_prompt,
                    messages=[m for m in messages if m['role'] != 'system'],
                )
                answer = (msg.content[0].text or '').strip()
        except Exception as exc:
            error_note = str(exc)
            logger.warning("Advisor provider %s failed: %s", backend, exc)

        raw_reasoning, answer = _extract_reasoning_and_answer(answer or '')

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

        reasoning_text = raw_reasoning or _build_analytical_reasoning(ctx, effort, used_mode)
        if not want_reasoning:
            reasoning_text = ''
        duration_ms = int((time.monotonic() - t0) * 1000)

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
            'id': uuid.uuid4().hex[:10],
            'verdict': (ctx['studio_live'] or {}).get('action', 'HOLD'),
            'risk_level': (ctx['arbiter'] or {}).get('risk_level', 'LOW'),
            'confidence': confidence,
            'effort': effort,
            'reasoning': reasoning_text,
            'duration_ms': duration_ms,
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
            resolved_chat_id = cls._append_history(entry, chat_id=chat_id, user=user)
            entry['chat_id'] = resolved_chat_id
        elif chat_id:
            entry['chat_id'] = chat_id
        return entry
