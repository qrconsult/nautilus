"""Теневой вердикт ИИ: вход, вызов провайдера и запись решения.

Модуль собирает плоский словарь «как выглядел сетап на момент создания
карточки», считает его отпечаток, спрашивает провайдера и пишет вердикт в
`SignalVerdict`. Торговлю вердикт не блокирует: это теневой проход.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from datetime import datetime, timedelta
from decimal import Decimal

from django.db.models import Q
from django.utils import timezone
from pydantic import BaseModel, Field

from apps.accounts.models import SystemGlobalSettings
from apps.decision.historical_stats import HistoricalStatsService
from apps.decision.models import AdvisorCredential, SignalVerdict
from apps.decision.provider_registry import CLI_PROVIDER_KINDS
from apps.execution.models import TradeProposal
from apps.market_data.indicators import indicator_snapshot

logger = logging.getLogger(__name__)

# Часы бюджета прохода. Обёртка на уровне модуля нужна, чтобы тест мог
# подменить `apps.decision.verdicts._monotonic`: патч `time.monotonic` до
# связанной ссылки не достаёт.
_monotonic = time.monotonic

PROMPT_VERSION = 'v1'

# Карточка старше этого срока получает терминальный вердикт без вызова модели:
# свечной истории для честного входа уже не собрать, а очередь не должна
# забиваться вечно ожидающими строками.
TOO_OLD_AFTER_DAYS = 7

# Потолок попыток для UNAVAILABLE: после третьей сбойной попытки карточка
# выходит из очереди, чтобы один мёртвый провайдер не крутился бесконечно.
MAX_ATTEMPTS = 3

# Бюджет прохода по умолчанию. Ноль в `ai_verdict_budget_sec` (поле допускает
# ноль и легко выставляется случайно) не глушит проход навсегда: ноль и None
# у бюджета означают «брать это значение».
DEFAULT_VERDICT_BUDGET_SEC = 60

# Меньше этого остатка бюджета вызов не начинаем: таймаут съел бы попытку и
# не дал ответа, а карточка выгорела бы из очереди впустую.
MIN_CALL_SECONDS = 5

SYSTEM_PROMPT = (
    'Ты — второй фильтр по уже сформированному сигналу правил. '
    'Правила решили, что сетап достоин входа; твоя задача — согласиться или отказать. '
    'Смотри на согласованность тренда и индикаторов, на волатильность (ATR), '
    'на ставку финансирования и открытый интерес, а также на тонкость базовых ставок: '
    'маленькая выборка — слабое свидетельство. '
    'Сомнение трактуй как отказ. '
    'Отвечай строго одним JSON-объектом ровно с четырьмя ключами: '
    '{"is_approved": true или false, "confidence": число от 0 до 1, '
    '"risk_level": "LOW" или "MEDIUM" или "HIGH", "reasoning": "обоснование"}. '
    'Не добавляй других ключей, не оборачивай JSON в markdown и не пиши текст вне JSON. '
    'Поле reasoning заполняй на русском языке.'
)

# Провайдеры, у которых есть SDK, и переменные окружения с их ключами.
_ENV_KEYS = {
    'google': 'GEMINI_API_KEY',
    'openai': 'OPENAI_API_KEY',
    'anthropic': 'ANTHROPIC_API_KEY',
}

# Единственные провайдеры, у которых есть ветка вызова в _call_provider.
# Настройка может выбрать и deepseek, но вызывать его теневым проходом нечем.
# `openai_compat` приходит не из настроек, а из профиля: у него есть адрес.
_SUPPORTED_PROVIDERS = ('google', 'openai', 'anthropic', 'openai_compat')

# Действующая модель по умолчанию: используется и в вызове, и в провенансе.
# `openai_compat` — ключ профильного вида: у него нет отдельного умолчания,
# но резолвер обязан назвать модель так же, как её назовёт вызов.
_DEFAULT_MODELS = {
    'google': 'gemini-2.5-flash',
    'openai': 'gpt-4o-mini',
    'anthropic': 'claude-3-5-haiku-20241022',
    'openai_compat': 'gpt-4o-mini',
}

_RISK_LEVELS = ('LOW', 'MEDIUM', 'HIGH')

_BASE_RATES_UNAVAILABLE = {'available': False, 'sample_size': 0, 'summary_line': ''}


class VerdictProviderError(Exception):
    """Единственный сбой, который теневой проход превращает в UNAVAILABLE."""


class VerdictConfigError(VerdictProviderError):
    """Сбой настройки, а не вызова: ключа нет или провайдер не поддержан.

    Отдельный класс нужен, чтобы не расходовать попытки: три «ключа нет»
    не должны превращать карточку в терминальный UNAVAILABLE — иначе к
    моменту, когда ключ появится, оценивать будет нечего.
    """


class VerdictPayload(BaseModel):
    """Ровно четыре ключа, которые обязана вернуть модель."""

    is_approved: bool = Field(description='Одобрен ли вход в сделку')
    confidence: float = Field(description='Уверенность от 0.0 до 1.0')
    risk_level: str = Field(description='Уровень риска: LOW, MEDIUM, HIGH')
    reasoning: str = Field(description='Обоснование решения на русском языке')


# Контракт пустого ряда индикаторов из Task 1 — ровно то, что возвращает
# indicator_snapshot, когда закрытых свечей нет.
_INDICATORS_UNAVAILABLE = {
    'close': None,
    'ema200': None,
    'ema50': None,
    'rsi14': None,
    'supertrend': [None, None, None],
    'atr_pct': None,
    'bars': 0,
    'last_candle_at': None,
}


def _empty_indicators() -> dict:
    """Свежая копия пустого снимка: список внутри не должен быть общим."""
    snapshot = dict(_INDICATORS_UNAVAILABLE)
    snapshot['supertrend'] = [None, None, None]
    return snapshot


def _as_float(value) -> float | None:
    """Decimal/строка/число → float; None, если значение отсутствует или битое."""
    if value is None:
        return None
    if isinstance(value, Decimal):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_iso(value) -> str | None:
    """datetime → ISO-строка; строки и None пропускаются как есть."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _rr_ratio(side: str, entry, stop, take_profit) -> float | None:
    """Отношение прибыли к риску; None, если тейка/стопа нет или риск нулевой."""
    entry_f = _as_float(entry)
    stop_f = _as_float(stop)
    take_f = _as_float(take_profit)
    if entry_f is None or stop_f is None or take_f is None:
        return None
    if side == 'SHORT':
        numerator = entry_f - take_f
        denominator = stop_f - entry_f
    else:
        numerator = take_f - entry_f
        denominator = entry_f - stop_f
    if not denominator:
        return None
    return numerator / denominator


def _parse_payload(raw: str) -> VerdictPayload:
    """Ответ модели → проверенный вердикт.

    Снимает markdown-обёртку, берёт JSON-объект от первой `{` через
    `raw_decode` (а не срезом до последней `}`) и прогоняет его через pydantic.
    У Anthropic нет режима строгого JSON, поэтому фигурная скобка в тексте после
    объекта не должна ломать разбор валидного ответа. Любой дефект —
    VerdictProviderError: недописанный ответ нельзя трактовать как согласие
    или отказ.
    """
    text = (raw or '').strip()
    start = text.find('{')
    if start == -1:
        raise VerdictProviderError('Ответ провайдера не содержит JSON-объекта')

    try:
        data, _end = json.JSONDecoder().raw_decode(text, start)
    except (TypeError, ValueError) as exc:
        raise VerdictProviderError(f'Ответ провайдера не разобран как JSON: {exc}') from exc

    try:
        payload = VerdictPayload(**data)
    except Exception as exc:
        raise VerdictProviderError(f'Ответ провайдера не соответствует схеме: {exc}') from exc

    # Модель любит отдавать 1.2 или -0.1: зажимаем в контракт.
    try:
        payload.confidence = min(1.0, max(0.0, float(payload.confidence)))
    except (TypeError, ValueError):
        payload.confidence = 0.0

    risk = str(payload.risk_level or '').strip().upper()
    payload.risk_level = risk if risk in _RISK_LEVELS else 'MEDIUM'
    payload.reasoning = str(payload.reasoning or '').strip()
    return payload


def _redact_key(text: object, api_key: str) -> str:
    """Текст без ключа провайдера.

    Длина текста сохраняется: ошибка шлюза нужна целиком как диагностика, её
    нельзя обрезать. Заменяется только непустой ключ — `str.replace('')`
    вставил бы маску между каждым символом и превратил текст в мусор.
    """
    cleaned = str(text or '')
    key = str(api_key or '')
    if key:
        cleaned = cleaned.replace(key, '***')
    return cleaned


def _capped_timeout(timeout_sec, time_cap: float | None):
    """Таймаут вызова, урезанный до остатка бюджета прохода.

    `time_cap=None` — бюджета нет, остаётся настроенный таймаут. Меньше
    секунды ждать бессмысленно: такой вызов всё равно не успеет, а нулевой
    таймаут в SDK ведёт себя как неблокирующий.
    """
    if time_cap is None:
        return timeout_sec
    try:
        remaining = float(time_cap)
    except (TypeError, ValueError):
        remaining = 1.0
    try:
        configured = float(timeout_sec)
    except (TypeError, ValueError):
        configured = remaining
    return max(1.0, min(configured, remaining))


def _call_provider(
    provider, model_name, api_key, system_prompt, user_content, timeout_sec,
    *, base_url='', max_tokens=None,
) -> str:
    """Один синхронный вызов провайдера. Возвращает сырой текст ответа.

    SDK импортируются внутри функции: отсутствие одного пакета не должно
    ломать импорт модуля. Любое исключение SDK — VerdictProviderError.

    `base_url` и `max_tokens` — только по имени: прежние позиционные вызовы
    (google/openai/anthropic) продолжают работать без изменений.
    """
    provider = str(provider or '').strip().lower()

    if provider == 'local':
        raise VerdictConfigError('Провайдер local не поддерживается теневым проходом')
    if provider in CLI_PROVIDER_KINDS:
        raise VerdictConfigError(
            f'CLI-провайдер {provider} не поддерживается фоновым теневым проходом вердиктов'
        )
    if not api_key:
        raise VerdictConfigError('Ключ провайдера не задан')

    try:
        timeout = max(1, int(timeout_sec or 20))
    except (TypeError, ValueError):
        timeout = 20

    try:
        if provider == 'google':
            from google import genai

            client = genai.Client(
                api_key=api_key,
                http_options={'timeout': timeout * 1000},
            )
            response = client.models.generate_content(
                model=model_name or _DEFAULT_MODELS['google'],
                contents=user_content,
                config={
                    'system_instruction': system_prompt,
                    'response_mime_type': 'application/json',
                },
            )
            return response.text or ''

        if provider == 'openai':
            from openai import OpenAI

            client = OpenAI(api_key=api_key, timeout=timeout)
            completion = client.chat.completions.create(
                model=model_name or _DEFAULT_MODELS['openai'],
                messages=[
                    {'role': 'system', 'content': system_prompt},
                    {'role': 'user', 'content': user_content},
                ],
                response_format={'type': 'json_object'},
            )
            return completion.choices[0].message.content or ''

        if provider == 'openai_compat':
            base_url = str(base_url or '').strip()
            if not base_url:
                # `None` в OpenAI(...) означает публичный api.openai.com, то есть
                # ключ чужого шлюза уехал бы не туда. Отказываемся до сети.
                raise VerdictConfigError(
                    'Не задан адрес API (base_url) для профиля провайдера.',
                )
            from openai import OpenAI

            from apps.decision.llm_client import fallback_models

            client = OpenAI(api_key=api_key, base_url=base_url, timeout=timeout)
            # None в теле запроса — это "max_tokens": null, а SDK такой ключ не
            # выбрасывает: часть шлюзов отвергает запрос с null. Поэтому либо
            # число, либо параметра нет вовсе.
            limits = {'max_tokens': max_tokens} if max_tokens else {}
            messages = [
                {'role': 'system', 'content': system_prompt},
                {'role': 'user', 'content': user_content},
            ]
            # Каталог облачных моделей мигает: перебираем основную модель
            # профиля и запасные из окружения, пока кто-то не ответит.
            errors = []
            for model_try in fallback_models(model_name):
                try:
                    completion = client.chat.completions.create(
                        model=model_try,
                        messages=messages,
                        temperature=0.2,
                        **limits,
                    )
                    content = completion.choices[0].message.content or ''
                    if content.strip():
                        return content
                    errors.append(f'{model_try}: пустой ответ')
                except Exception as exc:
                    errors.append(f'{model_try}: {exc}')
            raise VerdictProviderError('; '.join(errors[:3]))

        if provider == 'anthropic':
            from anthropic import Anthropic

            client = Anthropic(api_key=api_key, timeout=timeout)
            message = client.messages.create(
                model=model_name or _DEFAULT_MODELS['anthropic'],
                max_tokens=500,
                system=system_prompt,
                messages=[{'role': 'user', 'content': user_content}],
            )
            return message.content[0].text or ''
    except VerdictProviderError:
        raise
    except Exception as exc:
        raise VerdictProviderError(str(exc)) from exc

    raise VerdictConfigError(
        f'Провайдер {provider} не поддерживается теневым проходом',
    )


def _empty_run_result(enabled: bool) -> dict:
    """Полный набор счётчиков прохода: вызывающий код читает ключи всегда."""
    return {
        'enabled': enabled,
        'evaluated': 0,
        'approved': 0,
        'rejected': 0,
        'unavailable': 0,
        'skipped_budget': False,
        'expired': 0,
        'skipped_not_configured': False,
    }


def _pending_queryset(account=None, include_exhausted: bool = False):
    """Карточки, которым ещё нужен вердикт, в порядке создания.

    Фильтра по `status` здесь нет осознанно: завершённые сделки по определению
    уже не PENDING, и с таким фильтром теневая статистика осталась бы на нуле
    навсегда. Вход собирается из свечей, обрезанных на `created_at`, поэтому
    поздняя оценка не заглядывает в будущее.

    `include_exhausted` — путь восстановления: после выгоревшей очереди карточки
    с `attempts >= MAX_ATTEMPTS` возвращаются в работу. Возраст не сбрасывается:
    `TOO_OLD` остаётся терминальным при любом флаге.
    """
    queryset = TradeProposal.objects.filter(mode='MANUAL').select_related(
        'pair', 'account',
    )
    if account is not None:
        queryset = queryset.filter(account=account)

    if not include_exhausted:
        queryset = queryset.filter(
            Q(ai_verdict__isnull=True)
            | Q(
                ai_verdict__decision='UNAVAILABLE',
                ai_verdict__attempts__lt=MAX_ATTEMPTS,
            ),
        )
    # TOO_OLD — терминальный вердикт: попыток больше не будет.
    return queryset.exclude(ai_verdict__error='TOO_OLD').order_by('created_at')


class SignalVerdictService:
    """Сбор входа, вызов провайдера и запись теневого вердикта."""

    @staticmethod
    def build_input(proposal) -> dict:
        signal = proposal.signal or {}
        metrics = signal.get('metrics') or {}
        timeframe = str(signal.get('timeframe') or '1h')
        side = str(proposal.side or '').upper()

        entry_price = _as_float(proposal.entry_price)
        stop_loss = _as_float(proposal.stop_loss_price)
        take_profit = _as_float(proposal.take_profit_price)

        # Статистика может не посчитаться (нет истории, битые данные) — вход
        # обязан собраться всё равно, иначе одна пара роняет весь теневой проход.
        base_rates = dict(_BASE_RATES_UNAVAILABLE)
        try:
            computed = HistoricalStatsService.compute_setup_base_rates(
                proposal.pair,
                action=side,
                funding_rate_pct=_as_float(metrics.get('funding_rate_pct')),
                oi_change_24h_pct=_as_float(metrics.get('oi_change_24h_pct')),
                timeframe=timeframe,
                now=proposal.created_at,
            )
            base_rates = {
                'available': bool(computed.get('available')),
                'sample_size': int(computed.get('sample_size') or 0),
                'summary_line': str(computed.get('summary_line') or ''),
            }
        except Exception as exc:
            logger.debug("Базовые ставки недоступны для %s: %s", proposal.pair, exc)

        # Снимок индикаторов может упасть на битой свече — по той же причине,
        # что и базовые ставки: одна пара не должна ронять теневой проход.
        try:
            indicators = indicator_snapshot(
                proposal.pair, timeframe, now=proposal.created_at,
            )
        except Exception as exc:
            logger.debug("Индикаторы недоступны для %s: %s", proposal.pair, exc)
            indicators = _empty_indicators()

        return {
            'pair': proposal.pair.symbol,
            'side': side,
            'strategy': str(signal.get('strategy') or ''),
            'timeframe': timeframe,
            'entry_price': entry_price,
            'stop_loss': stop_loss,
            'take_profit': take_profit,
            'stop_pct': _as_float(signal.get('stop_pct')),
            'rr_ratio': _rr_ratio(side, entry_price, stop_loss, take_profit),
            'rules_reason': str(proposal.reason or ''),
            'signal_at': _as_iso(signal.get('signal_at')) or _as_iso(proposal.created_at),
            'derivatives': {
                'funding_rate_pct': _as_float(metrics.get('funding_rate_pct')),
                'oi_usd': _as_float(metrics.get('oi_usd')),
                'oi_change_24h_pct': _as_float(metrics.get('oi_change_24h_pct')),
            },
            'indicators': indicators,
            'base_rates': base_rates,
        }

    @staticmethod
    def input_digest(snapshot: dict) -> str:
        payload = json.dumps(
            snapshot, sort_keys=True, ensure_ascii=False, default=str,
        )
        return hashlib.sha256(payload.encode('utf-8')).hexdigest()

    @staticmethod
    def _legacy_call_config(settings) -> dict:
        """Прежний резолв: провайдер, модель и ключ из глобальных настроек.

        Модель резолвится здесь один раз: если настройка пуста, берётся
        умолчание провайдера, и запись вердикта хранит ту же модель, что
        реально уходит в вызов.
        """
        provider = str(settings.default_llm_provider or '').strip().lower()
        model_name = (
            str(settings.default_model_name or '').strip()
            or _DEFAULT_MODELS.get(provider, '')
        )

        # Локальная LLM теневому проходу недоступна: ключа у неё нет.
        if provider == 'local':
            api_key = ''
        else:
            api_key = (AdvisorCredential.get_key() or '').strip()
            if not api_key:
                env_name = _ENV_KEYS.get(provider)
                api_key = (os.getenv(env_name) or '').strip() if env_name else ''

        return {
            'provider': provider,
            'model': model_name,
            'api_key': api_key,
            'base_url': '',
            'max_tokens': None,
            'timeout_sec': settings.ai_verdict_timeout_sec,
            'profile_id': None,
        }

    @staticmethod
    def resolve_call_config(settings=None) -> dict:
        """Полная конфигурация одного вызова: провайдер, модель, ключ и лимиты.

        Активный профиль главнее глобальных настроек: адрес, ключ и лимиты
        берутся из него целиком, а не смешиваются с файлом Советника. Без
        профиля остаётся прежний резолв, а `base_url`/`max_tokens` пусты:
        ветки google/openai/anthropic их не используют.
        """
        if settings is None:
            settings = SystemGlobalSettings.get_settings()
        profile = settings.active_llm_profile
        if profile is None:
            return SignalVerdictService._legacy_call_config(settings)
        kind = str(profile.kind or '').strip().lower()
        model = str(profile.default_model or '').strip()
        if not model:
            # Пустая модель профиля: умолчание подставляется один раз здесь,
            # чтобы запись вердикта хранила ту же модель, что уходит в вызов.
            # Иначе две разные профильные записи выглядели бы одинаково.
            model = _DEFAULT_MODELS.get(kind) or _DEFAULT_MODELS['openai']
        return {
            'provider': kind,
            'model': model,
            'api_key': (profile.api_key or '').strip(),
            'base_url': str(profile.base_url or '').strip(),
            'max_tokens': profile.max_tokens,
            'timeout_sec': profile.timeout_sec,
            'profile_id': profile.pk,
        }

    @staticmethod
    def resolve_provider(settings=None) -> tuple[str, str, str]:
        """Провайдер, действующая модель и ключ теневого прохода.

        Считается через `resolve_call_config`, поэтому профиль и настройки не
        могут разойтись между вызовом провайдера и записью вердикта.
        """
        config = SignalVerdictService.resolve_call_config(settings)
        return config['provider'], config['model'], config['api_key']

    @staticmethod
    def is_configured() -> bool:
        """Готов ли выбранный провайдер к вызову. Для экрана, не для evaluate."""
        config = SignalVerdictService.resolve_call_config()
        if not config['api_key'] or config['provider'] not in _SUPPORTED_PROVIDERS:
            return False
        # Профиль без адреса _call_provider отвергнет: экран не должен
        # обещать вызов, которого не будет.
        if config['provider'] == 'openai_compat' and not config['base_url']:
            return False
        return True

    @staticmethod
    def evaluate(
        proposal, force: bool = False, *, time_cap: float | None = None,
    ) -> SignalVerdict:
        """Спросить провайдера и записать вердикт в ту же строку при повторе.

        `time_cap` — остаток бюджета прохода в секундах: одиночный вызов не
        должен пережить бюджет, поэтому таймаут урезается до остатка.
        """
        # Читаем из базы, а не через обратную связь: update_or_create обновляет
        # только строку вердикта и кэш `proposal.ai_verdict` не сбрасывает.
        existing = SignalVerdict.objects.filter(proposal=proposal).first()
        if existing is not None and not force:
            if existing.decision != 'UNAVAILABLE' or existing.attempts >= MAX_ATTEMPTS:
                return existing

        # Битая карточка (signal не объект) должна стать штатным UNAVAILABLE
        # с записью, а не необработанным исключением внутри build_input.
        snapshot = {}
        digest = ''
        # Признак «провайдера не спрашивали»: попытка не потрачена.
        config_failed = False
        # Один запрос настроек на сигнал: тот же объект уходит в резолвер.
        settings = SystemGlobalSettings.get_settings()
        call_config = SignalVerdictService.resolve_call_config(settings)
        provider = call_config['provider']
        model_name = call_config['model']
        api_key = call_config['api_key']
        timeout_sec = _capped_timeout(call_config['timeout_sec'], time_cap)

        started = time.monotonic()
        raw = ''
        try:
            if not isinstance(proposal.signal or {}, dict):
                raise VerdictProviderError('Сигнал карточки повреждён: ожидался объект')

            snapshot = SignalVerdictService.build_input(proposal)
            digest = SignalVerdictService.input_digest(snapshot)
            user_content = (
                'Сетап на момент сигнала:\n'
                + json.dumps(snapshot, ensure_ascii=False, indent=2, default=str)
            )
            raw = _call_provider(
                provider,
                model_name,
                api_key,
                SYSTEM_PROMPT,
                user_content,
                timeout_sec,
                base_url=call_config['base_url'],
                max_tokens=call_config['max_tokens'],
            )
            payload = _parse_payload(raw)
        except VerdictConfigError as exc:
            decision = 'UNAVAILABLE'
            confidence = None
            risk_level = ''
            reasoning = ''
            error = _redact_key(exc, api_key)
            # Попытка не потрачена: провайдер не спрашивали. Счётчик остаётся
            # прежним, и карточка не выгорит из очереди.
            config_failed = True
        except VerdictProviderError as exc:
            decision = 'UNAVAILABLE'
            confidence = None
            risk_level = ''
            reasoning = ''
            # Шлюз может отразить заголовок Authorization в теле ошибки:
            # ключ не должен попасть ни в запись вердикта, ни в экран.
            error = _redact_key(exc, api_key)
        else:
            decision = 'APPROVE' if payload.is_approved else 'REJECT'
            confidence = payload.confidence
            risk_level = payload.risk_level
            reasoning = payload.reasoning
            error = ''

        latency_ms = max(0, int(round((time.monotonic() - started) * 1000)))

        previous_attempts = existing.attempts if existing is not None else 0
        attempts_value = previous_attempts if config_failed else previous_attempts + 1

        verdict, _ = SignalVerdict.objects.update_or_create(
            proposal=proposal,
            defaults={
                'account': proposal.account,
                'decision': decision,
                'confidence': confidence,
                'risk_level': risk_level,
                'reasoning': reasoning,
                'provider': provider,
                'model_name': model_name,
                'prompt_version': PROMPT_VERSION,
                'latency_ms': latency_ms,
                # Монотонный счётчик вызовов: сбой не обнуляет историю попыток.
                'attempts': attempts_value,
                'error': error,
                # Провенанс пишется и при сбое, иначе повтор затрёт вход неудачи.
                'input_digest': digest,
                'input_snapshot': snapshot,
                'raw_response': (raw or '')[:4000],
                'pair_symbol': str(snapshot.get('pair') or ''),
                'strategy': str(snapshot.get('strategy') or ''),
                'timeframe': str(snapshot.get('timeframe') or ''),
                'side': str(snapshot.get('side') or ''),
            },
        )
        return verdict

    @staticmethod
    def pending_count(account=None) -> int:
        """Сколько карточек ещё ждут вердикта."""
        return _pending_queryset(account).count()

    @staticmethod
    def run(
        account=None,
        limit: int | None = None,
        budget_sec: int | None = None,
        force: bool = False,
    ) -> dict:
        """Один проход по очереди: просрочка, лимит карточек и бюджет по часам.

        Возвращает полный набор счётчиков даже при выключенном флаге: вызывающий
        код читает ключи без проверок. `force` возвращает в очередь карточки с
        исчерпанными попытками — путь восстановления после выгоревшей очереди.
        """
        settings = SystemGlobalSettings.get_settings()
        if not settings.ai_verdict_enabled:
            return _empty_run_result(False)

        if not SignalVerdictService.is_configured():
            # Проход без ключа бессмысленен и опасен: каждая карточка
            # получила бы «нет ответа». Отказываемся целиком, не трогая очередь.
            logger.warning(
                "AI verdicts: провайдер не настроен, проход пропущен",
            )
            result = _empty_run_result(True)
            result['skipped_not_configured'] = True
            return result

        result = _empty_run_result(True)

        # `None` — «взять из настроек». Ноль остаётся нулём: это валидный лимит.
        if limit is None:
            limit = settings.ai_verdict_batch_size
        # У бюджета ноль не валиден: поле в админке выставляется случайно, а
        # последствие молчаливое — deadline наступает сразу и проход навсегда
        # ничего не делает без единой строки в логе. Ноль и None — «по умолчанию».
        budget_sec = (
            budget_sec
            or settings.ai_verdict_budget_sec
            or DEFAULT_VERDICT_BUDGET_SEC
        )

        cards = list(_pending_queryset(account, include_exhausted=force))

        # Бюджет покрывает весь проход, а не только вызовы провайдера: deadline
        # считается до первой записи, включая проход по просроченным карточкам.
        deadline = _monotonic() + int(budget_sec)

        # Просрочка считается до обхода очереди: такие карточки получают
        # терминальный вердикт и в evaluated/unavailable не попадают.
        stale_before = timezone.now() - timedelta(days=TOO_OLD_AFTER_DAYS)
        # Провайдер резолвится только если просрочка реально есть: обращение к
        # AdvisorCredential и окружению на каждом прогоне не нужно.
        provider_info = None

        fresh_cards = []
        for proposal in cards:
            if proposal.created_at is None or proposal.created_at >= stale_before:
                fresh_cards.append(proposal)
                continue

            # Первый проход после включения флага на существующей базе выгреб
            # бы весь архив карточек старше недели одним куском, по два запроса
            # на карточку. Остаток остаётся в очереди до следующего прохода.
            if _monotonic() >= deadline:
                result['skipped_budget'] = True
                break

            if provider_info is None:
                provider_info = SignalVerdictService.resolve_provider(settings)
            provider, model_name, _api_key = provider_info

            signal = proposal.signal if isinstance(proposal.signal, dict) else {}
            # `account` обязателен: update_or_create создаёт строку впервые,
            # и без него падает NOT NULL. Снимок не считается — вход не нужен.
            # Провенанс вызова очищается явно: повтор по строке с настоящей
            # попыткой иначе оставил бы снимок старого провайдера рядом с новым
            # provider/model_name.
            SignalVerdict.objects.update_or_create(
                proposal=proposal,
                defaults={
                    'account': proposal.account,
                    'decision': 'UNAVAILABLE',
                    # Провайдер не вызывался ни разу: счётчик это отражает, а
                    # терминальность обеспечивает error='TOO_OLD'.
                    'attempts': 0,
                    'error': 'TOO_OLD',
                    'provider': provider,
                    'model_name': model_name,
                    'prompt_version': PROMPT_VERSION,
                    'input_digest': '',
                    'input_snapshot': {},
                    'raw_response': '',
                    'latency_ms': None,
                    'confidence': None,
                    'reasoning': '',
                    'pair_symbol': proposal.pair.symbol if proposal.pair_id else '',
                    'strategy': str(signal.get('strategy') or ''),
                    'timeframe': str(signal.get('timeframe') or ''),
                    'side': str(proposal.side or ''),
                },
            )
            result['expired'] += 1

        processed = 0
        for proposal in fresh_cards:
            if processed >= limit:
                break
            # Проверка перед вызовом: бюджет уже съеден — остаток остаётся
            # в очереди нетронутым, следующий проход его подберёт.
            if _monotonic() >= deadline:
                result['skipped_budget'] = True
                break
            # Остаток бюджета — потолок для одного вызова. Слишком короткий
            # остаток не начинаем: кончится таймаутом, а он тратит попытку.
            remaining = deadline - _monotonic()
            if remaining < MIN_CALL_SECONDS:
                result['skipped_budget'] = True
                break

            # Одна битая карточка не должна ронять проход и не должна навсегда
            # заслонять остальные: очередь отсортирована по created_at, и такая
            # карточка встала бы в ту же позицию при каждом прогоне.
            try:
                verdict = SignalVerdictService.evaluate(
                    proposal, force=force, time_cap=remaining,
                )
            except Exception as exc:
                logger.warning(
                    "Теневой вердикт не записан для карточки %s: %s",
                    proposal.pk, exc,
                )
                continue

            # Счётчики растут только после успешного возврата: упавшая карточка
            # не считается оценённой.
            processed += 1
            result['evaluated'] += 1
            if verdict.decision == 'APPROVE':
                result['approved'] += 1
            elif verdict.decision == 'REJECT':
                result['rejected'] += 1
            else:
                result['unavailable'] += 1

        return result
