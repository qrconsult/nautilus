"""Гибридный битемпоральный экстрактор рыночных событий и тезисов (Rule Baseline + LLM Extractor)."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Callable, Literal

from django.db import transaction
from django.utils import timezone as dj_tz
from pydantic import BaseModel, Field, field_validator

from apps.decision.influencer_context import (
    _COIN_ALIASES,
    _bias_from_scores,
    _doc_mentions_base,
    _score_text,
    extract_contextual_levels,
)
from apps.decision.models import AssetClaim, TimelineEvent
from apps.decision.rag import KnowledgeRAGService
from apps.decision.vector_store import parse_doc_datetime

logger = logging.getLogger(__name__)

DIRECT_LLM_BACKENDS = ('openai_compat', 'google', 'anthropic')
# CLI-провайдеры советника: ключ не нужен, запрос идёт через локальный CLI.
CLI_LLM_BACKENDS = ('opencode_cli', 'hermes_cli', 'agy_cli')
LLM_BACKENDS = DIRECT_LLM_BACKENDS + CLI_LLM_BACKENDS

# Признаки того, что сломан сам провайдер, а не конкретное событие. При таких
# ошибках повторять вызов для каждого документа бессмысленно: задача остановится
# и сообщит причину, вместо того чтобы часами молча откатываться на правила.
_FATAL_LLM_MARKERS = (
    'free usage limit',
    'usage limit reached',
    'quota',
    'insufficient',
    'not enough',
    'balance',
    'unauthorized',
    'invalid api key',
    'authentication',
    'unknown model',
    'not supported',
    'not configured',
    'model not found',
)
TOPIC_ENUM = (
    'macro_rates',
    'geopolitics',
    'etf_regulation',
    'exchange_flow',
    'hack_exploit',
    'narrative_hype',
    'technical_call',
    'other',
)
SENTIMENT_ENUM = ('BULLISH', 'BEARISH', 'NEUTRAL')
HORIZON_ENUM = ('intraday', 'swing', 'macro')
CLAIM_TYPE_ENUM = ('direction_call', 'target_level', 'risk_warning', 'macro_driver', 'onchain_flow')


def _clamp_number(val: object, low: float, high: float, default: float) -> float:
    """Приводит число от модели к диапазону вместо отказа от всего события."""
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    if num != num:  # NaN
        return default
    return max(low, min(high, num))


class ExtractedClaimPayload(BaseModel):
    """Pydantic-схема отдельного тезиса по активу внутри события."""

    asset: str = Field(..., min_length=1, max_length=16)
    stance: Literal['BULLISH', 'BEARISH', 'NEUTRAL'] = 'NEUTRAL'
    claim_type: Literal[
        'direction_call',
        'target_level',
        'risk_warning',
        'macro_driver',
        'onchain_flow',
    ] = 'direction_call'
    entry_zone_usd: float | None = None
    target_price_usd: float | None = None
    invalidation_price_usd: float | None = None
    horizon_hours: int = Field(default=72, ge=1, le=2160)
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    quote: str = Field(default='', max_length=400)

    @field_validator('asset', mode='before')
    @classmethod
    def _clean_asset(cls, val: object) -> str:
        return str(val or 'GLOBAL').strip().upper()[:16]

    @field_validator('stance', mode='before')
    @classmethod
    def _clean_stance(cls, val: object) -> str:
        up = str(val or 'NEUTRAL').strip().upper()
        return up if up in SENTIMENT_ENUM else 'NEUTRAL'

    @field_validator('claim_type', mode='before')
    @classmethod
    def _clean_claim_type(cls, val: object) -> str:
        # Модели регулярно отвечают своим словом вместо значения из списка.
        # Раньше это рушило всё событие; теперь неизвестное сводим к
        # 'direction_call', как и остальные мягкие поля.
        low = str(val or '').strip().lower().replace(' ', '_').replace('-', '_')
        return low if low in CLAIM_TYPE_ENUM else 'direction_call'

    @field_validator('quote', mode='before')
    @classmethod
    def _clean_quote(cls, val: object) -> str:
        return ' '.join(str(val or '').split())[:400]

    @field_validator('horizon_hours', mode='before')
    @classmethod
    def _clean_horizon_hours(cls, val: object) -> int:
        # Модель может назвать горизонт вроде «год» (8760 ч). Схема допускает
        # до 2160 ч, и раньше такое значение выбрасывало всё событие.
        return int(_clamp_number(val, 1, 2160, 72))

    @field_validator('confidence', mode='before')
    @classmethod
    def _clean_confidence(cls, val: object) -> float:
        return _clamp_number(val, 0.0, 1.0, 0.5)


class ExtractedEventPayload(BaseModel):
    """Строгая Pydantic-схема структурированного события от LLM или Rule-парсера."""

    topic: Literal[
        'macro_rates',
        'geopolitics',
        'etf_regulation',
        'exchange_flow',
        'hack_exploit',
        'narrative_hype',
        'technical_call',
        'other',
    ] = 'other'
    sentiment: Literal['BULLISH', 'BEARISH', 'NEUTRAL'] = 'NEUTRAL'
    sentiment_score: float = Field(default=0.0, ge=-1.0, le=1.0)
    importance: int = Field(default=2, ge=1, le=5)
    horizon_tag: Literal['intraday', 'swing', 'macro'] = 'swing'
    event_date_mentioned: str | None = None
    summary_ru: str = Field(default='', max_length=1200)
    claims: list[ExtractedClaimPayload] = Field(default_factory=list)

    @field_validator('sentiment', mode='before')
    @classmethod
    def _clean_sentiment(cls, val: object) -> str:
        up = str(val or 'NEUTRAL').strip().upper()
        return up if up in SENTIMENT_ENUM else 'NEUTRAL'

    @field_validator('sentiment_score', mode='before')
    @classmethod
    def _clean_sentiment_score(cls, val: object) -> float:
        return _clamp_number(val, -1.0, 1.0, 0.0)

    @field_validator('importance', mode='before')
    @classmethod
    def _clean_importance(cls, val: object) -> int:
        return int(_clamp_number(val, 1, 5, 2))

    @field_validator('topic', mode='before')
    @classmethod
    def _clean_topic(cls, val: object) -> str:
        low = str(val or '').strip().lower().replace(' ', '_').replace('-', '_')
        return low if low in TOPIC_ENUM else 'other'

    @field_validator('horizon_tag', mode='before')
    @classmethod
    def _clean_horizon(cls, val: object) -> str:
        low = str(val or '').strip().lower().replace(' ', '_').replace('-', '_')
        return low if low in HORIZON_ENUM else 'swing'

    @field_validator('summary_ru', mode='before')
    @classmethod
    def _clean_summary(cls, val: object) -> str:
        return ' '.join(str(val or '').split())[:1200]


_TOPIC_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ('hack_exploit', ('взлом', 'хаке', 'украл', 'эксплойт', 'hack', 'exploit', 'breach', 'drain', 'rug')),
    ('etf_regulation', ('etf', 'sec', 'cftc', 'регул', 'закон', 'одобрен', 'иск', 'штраф', 'mica', 'blackrock', 'grayscale')),
    ('macro_rates', ('фрс', 'fed', 'fomc', 'пауэлл', 'powell', 'ставк', 'cpi', 'инфляц', 'pce', 'gdp', 'ввп', 'доходност', 'dxy', 'vix', 'treasury', 'ливкидн')),
    ('geopolitics', ('войн', 'конфликт', 'санкц', 'нефт', 'opec', 'brent', 'wti', 'удар', 'тариф', 'пошлин', 'трамп', 'геополитик', 'ближн', 'израил', 'иран')),
    ('exchange_flow', ('ликвидац', 'фандинг', 'funding', 'отток', 'приток', 'бирж', 'binance', 'bybit', 'coinbase', 'open interest', 'открытый интерес', 'киты', 'whale')),
    ('technical_call', ('уровн', 'поддержк', 'сопротивл', 'пробой', 'цель', 'тейк', 'стоп', 'паттерн', 'свеч', 'дивергенц', 'supertrend', 'rsi', 'ema', 'лонг', 'шорт')),
    ('narrative_hype', ('альтсезон', 'буллран', 'эйфори', 'паник', 'fomo', 'мемкоин', 'нарратив', 'тренд')),
)

_PRICE_HINT_RE = re.compile(r'(\$?\d{2,6}(?:[.,]\d+)?\s*(?:к|k|тыс)?|\d{2,3}[,\s]\d{3})', re.IGNORECASE)
_DATE_YMD_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_SENTENCE_SPLIT_RE = re.compile(r'(?<=[.!?])\s+|\n+')


def _classify_topic(text_lower: str) -> str:
    for topic, hints in _TOPIC_RULES:
        if any(h in text_lower for h in hints):
            return topic
    return 'other'


def _classify_horizon(text_lower: str, topic: str) -> tuple[str, int]:
    if any(k in text_lower for k in ('скальп', 'внутри дня', 'интрадей', '15m', '1h', 'сегодня вечером', 'intraday')):
        return 'intraday', 12
    if topic in ('macro_rates', 'geopolitics', 'etf_regulation') or any(
        k in text_lower for k in ('месяц', 'квартал', 'цикл', 'год', 'долгосрок', 'макро', 'macro')
    ):
        return 'macro', 168
    return 'swing', 72


def _known_base_assets() -> set[str]:
    bases = set(_COIN_ALIASES.keys())
    try:
        from apps.exchanges.models import TradingPair
        db_bases = {
            str(b).strip().upper()
            for b in TradingPair.objects.filter(is_active=True).values_list('base_asset', flat=True)
            if b
        }
        bases |= db_bases
    except Exception:
        pass
    return bases


def _canonicalize_asset(raw_asset: str, known_bases: set[str]) -> str | None:
    cleaned = str(raw_asset or '').strip().upper().lstrip('$')
    if '/' in cleaned:
        cleaned = cleaned.split('/')[0].strip()
    if cleaned in ('GLOBAL', 'MACRO', 'MARKET', 'ALL'):
        return 'GLOBAL'
    if cleaned in known_bases:
        return cleaned
    low = cleaned.lower()
    for base, aliases in _COIN_ALIASES.items():
        if low == base.lower() or low in aliases:
            return base
    return None


def prepare_text_for_llm(title: str, text: str, max_chars: int = 6000) -> str:
    """Нормирует текст до max_chars, сохраняя начало, середину и абзацы с тикерами/уровнями."""
    clean_title = ' '.join((title or '').split()).strip()
    raw = str(text or '').strip()
    if not raw:
        return clean_title[:max_chars]

    paragraphs = [p.strip() for p in re.split(r'\n{1,}', raw) if p.strip()]
    if len(paragraphs) <= 1 and len(raw) > 1200:
        paragraphs = [s.strip() for s in _SENTENCE_SPLIT_RE.split(raw) if s.strip()]

    known = sorted(_known_base_assets())
    selected: list[str] = []
    used_idx: set[int] = set()

    def _add_idx(idx: int) -> None:
        if 0 <= idx < len(paragraphs) and idx not in used_idx:
            used_idx.add(idx)
            selected.append(paragraphs[idx])

    for i in range(min(3, len(paragraphs))):
        _add_idx(i)
    mid = len(paragraphs) // 2
    for i in range(max(0, mid - 1), min(len(paragraphs), mid + 2)):
        _add_idx(i)

    for idx, p in enumerate(paragraphs):
        if idx in used_idx:
            continue
        low = p.lower()
        has_price = bool(_PRICE_HINT_RE.search(p))
        has_ticker = any(_doc_mentions_base(b, p, low) for b in known[:25])
        if has_ticker or has_price:
            _add_idx(idx)

    if len(selected) < len(paragraphs):
        for idx in range(len(paragraphs)):
            if len('\n'.join(selected)) >= max_chars:
                break
            _add_idx(idx)

    body = '\n'.join(selected)
    joined = f"Заголовок: {clean_title}\n\nТекст:\n{body}".strip() if clean_title else body
    return joined[:max_chars]


def _lookup_nearest_candle_price(asset: str, ref_dt: datetime | None) -> float | None:
    if not asset or asset == 'GLOBAL':
        return None
    try:
        from apps.market_data.models import Candle
        qs = Candle.objects.filter(pair__base_asset__iexact=asset)
        if ref_dt is not None:
            before = qs.filter(timestamp__lte=ref_dt).order_by('-timestamp').values_list('close', flat=True).first()
            if before is not None:
                return float(before)
        latest = qs.order_by('-timestamp').values_list('close', flat=True).first()
        return float(latest) if latest is not None else None
    except Exception:
        return None


def ground_and_sanitize_payload(
    payload: ExtractedEventPayload,
    title: str,
    text: str,
    published_at: datetime | None = None,
) -> tuple[ExtractedEventPayload, list[str]]:
    """Проверяет тикеры (Ticker Grounding) и адекватность цен (Price Sanity Guard)."""
    warnings: list[str] = []
    known_bases = _known_base_assets()
    full_raw = f"{title or ''} {text or ''}"
    full_low = full_raw.lower()
    is_macro_topic = payload.topic in ('macro_rates', 'geopolitics', 'etf_regulation')

    grounded_claims: list[ExtractedClaimPayload] = []
    seen_pairs: set[tuple[str, str]] = set()

    for claim in payload.claims:
        canon = _canonicalize_asset(claim.asset, known_bases)
        if canon is None:
            warnings.append(f"dropped_unknown_asset:{claim.asset}")
            continue
        if canon != 'GLOBAL':
            mentioned = _doc_mentions_base(canon, full_raw, full_low)
            if not mentioned and not (is_macro_topic and canon in ('BTC', 'ETH')):
                warnings.append(f"dropped_unmentioned_asset:{canon}")
                continue

        ref_px = _lookup_nearest_candle_price(canon, published_at)
        entry_px = claim.entry_zone_usd
        target_px = claim.target_price_usd
        inval_px = claim.invalidation_price_usd

        for field_name, val in (
            ('entry_zone_usd', entry_px),
            ('target_price_usd', target_px),
            ('invalidation_price_usd', inval_px),
        ):
            if val is None:
                continue
            if not math.isfinite(val) or val <= 0:
                warnings.append(f"nulled_nonpositive_{field_name}:{canon}")
                if field_name == 'entry_zone_usd':
                    entry_px = None
                elif field_name == 'target_price_usd':
                    target_px = None
                else:
                    inval_px = None
                continue
            if ref_px and ref_px > 0 and (val > ref_px * 10.0 or val < ref_px * 0.1):
                warnings.append(f"nulled_out_of_range_{field_name}:{canon}={val}_vs_{ref_px:.2f}")
                if field_name == 'entry_zone_usd':
                    entry_px = None
                elif field_name == 'target_price_usd':
                    target_px = None
                else:
                    inval_px = None

        dedupe_key = (canon, claim.stance)
        if dedupe_key in seen_pairs and target_px is None and inval_px is None:
            continue
        seen_pairs.add(dedupe_key)

        grounded_claims.append(
            claim.model_copy(
                update={
                    'asset': canon,
                    'entry_zone_usd': entry_px,
                    'target_price_usd': target_px,
                    'invalidation_price_usd': inval_px,
                }
            )
        )

    cleaned = payload.model_copy(update={'claims': grounded_claims})
    return cleaned, warnings


class RuleBasedExtractor:
    """Детерминированный локальный экстрактор событий и по-активных тезисов без сети и ключей."""

    @classmethod
    def extract(
        cls,
        title: str,
        text: str,
        source_label: str = '',
        published_at: datetime | None = None,
        is_macro_source: bool = False,
    ) -> ExtractedEventPayload:
        clean_title = ' '.join((title or '').split()).strip()
        raw_text = str(text or '').strip()
        full_raw = f"{clean_title}. {raw_text}".strip()
        full_low = full_raw.lower()

        bull, bear, risk_flags = _score_text(full_low)
        sentiment, _ = _bias_from_scores(bull, bear)
        if sentiment == 'MIXED':
            sentiment = 'NEUTRAL'

        total_hits = bull + bear
        if total_hits > 0:
            score = max(-1.0, min(1.0, round((bull - bear) / max(3, total_hits), 3)))
        else:
            score = 0.0

        topic = _classify_topic(full_low)
        if is_macro_source and topic == 'other':
            topic = 'macro_rates'
        horizon_tag, default_horizon_h = _classify_horizon(full_low, topic)

        importance = 2
        if topic in ('hack_exploit', 'macro_rates', 'geopolitics') and (risk_flags or abs(score) >= 0.4):
            importance = 4
        elif len(risk_flags) >= 2 or abs(score) >= 0.6 or total_hits >= 5:
            importance = 4 if len(risk_flags) >= 2 else 3
        elif total_hits == 0 and not risk_flags:
            importance = 1

        sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(full_raw) if s.strip()]
        if not sentences and clean_title:
            sentences = [clean_title]

        known_bases = sorted(_known_base_assets())
        claims: list[ExtractedClaimPayload] = []
        mentioned_assets: list[str] = []

        for base in known_bases:
            if not _doc_mentions_base(base, full_raw, full_low):
                continue
            mentioned_assets.append(base)
            hit_indices = [
                idx for idx, sent in enumerate(sentences)
                if _doc_mentions_base(base, sent, sent.lower())
            ]
            local_chunks: list[str] = []
            seen_idx: set[int] = set()
            for idx in hit_indices:
                for j in range(max(0, idx - 1), min(len(sentences), idx + 2)):
                    if j in seen_idx:
                        continue
                    sent_j = sentences[j]
                    sent_j_low = sent_j.lower()
                    if j != idx and not _doc_mentions_base(base, sent_j, sent_j_low):
                        # Не забираем чужое предложение, если в нём явно обсуждается другой актив
                        other_asset = any(
                            other != base and _doc_mentions_base(other, sent_j, sent_j_low)
                            for other in known_bases
                        )
                        if other_asset:
                            continue
                    seen_idx.add(j)
                    local_chunks.append(sent_j)
            local_text = ' '.join(local_chunks) if local_chunks else full_raw
            local_bull, local_bear, local_flags = _score_text(local_text.lower())
            local_sent, _ = _bias_from_scores(local_bull, local_bear)
            if local_sent == 'MIXED':
                local_sent = sentiment if sentiment != 'NEUTRAL' else 'NEUTRAL'
            if local_sent == 'NEUTRAL' and local_bull == 0 and local_bear == 0 and sentiment != 'NEUTRAL':
                local_sent = sentiment

            target_px = None
            inval_px = None
            entry_px = None
            levels = extract_contextual_levels(local_text, asset=base, source=source_label, limit=4)
            for lv in levels:
                if lv['role'] == 'target' and target_px is None:
                    target_px = float(lv['price'])
                elif lv['role'] == 'support' and entry_px is None:
                    entry_px = float(lv['price'])
                elif lv['role'] == 'resistance' and target_px is None and local_sent == 'BULLISH':
                    target_px = float(lv['price'])

            claim_type = 'target_level' if (target_px or entry_px) else (
                'risk_warning' if local_flags else 'direction_call'
            )
            conf = min(0.85, 0.42 + 0.08 * (local_bull + local_bear) + (0.1 if target_px else 0.0))
            quote = (local_chunks[0] if local_chunks else clean_title)[:380]

            claims.append(
                ExtractedClaimPayload(
                    asset=base,
                    stance=local_sent,
                    claim_type=claim_type,
                    entry_zone_usd=entry_px,
                    target_price_usd=target_px,
                    invalidation_price_usd=inval_px,
                    horizon_hours=default_horizon_h,
                    confidence=round(conf, 2),
                    quote=quote,
                )
            )

        if not claims and (is_macro_source or topic in ('macro_rates', 'geopolitics', 'etf_regulation')):
            claims.append(
                ExtractedClaimPayload(
                    asset='GLOBAL',
                    stance=sentiment,
                    claim_type='macro_driver',
                    horizon_hours=default_horizon_h,
                    confidence=0.6 if total_hits > 0 else 0.45,
                    quote=clean_title[:380],
                )
            )

        summary_pieces = []
        if clean_title:
            summary_pieces.append(clean_title)
        if mentioned_assets:
            summary_pieces.append(f"Активы: {', '.join(mentioned_assets[:6])}.")
        if risk_flags:
            summary_pieces.append(f"Риски: {', '.join(risk_flags[:3])}.")
        summary_ru = ' '.join(summary_pieces)[:1200]

        return ExtractedEventPayload(
            topic=topic,
            sentiment=sentiment,
            sentiment_score=score,
            importance=importance,
            horizon_tag=horizon_tag,
            event_date_mentioned=published_at.date().isoformat() if published_at else None,
            summary_ru=summary_ru,
            claims=claims,
        )


def _strip_json_fences(raw: str) -> str:
    txt = str(raw or '').strip()
    if txt.startswith('```'):
        txt = re.sub(r'^```(?:json)?\s*', '', txt, flags=re.IGNORECASE)
        txt = re.sub(r'\s*```$', '', txt)
    first_brace = txt.find('{')
    last_brace = txt.rfind('}')
    if first_brace != -1 and last_brace != -1 and last_brace > first_brace:
        return txt[first_brace:last_brace + 1]
    return txt


def _is_fatal_llm_error(exc: BaseException | str) -> bool:
    """True, если ошибка означает проблему провайдера, а не отдельного события."""
    text = str(exc or '').lower()
    return any(marker in text for marker in _FATAL_LLM_MARKERS)


def _parse_json_payload(raw: str) -> dict:
    """Достать JSON-объект из ответа модели.

    CLI-провайдеры иногда добавляют рассуждения вокруг JSON, поэтому сначала
    пробуем разобрать ответ целиком, затем ищем первый корректный объект.
    """
    txt = _strip_json_fences(raw)
    try:
        parsed = json.loads(txt)
    except (ValueError, TypeError):
        parsed = None
    if isinstance(parsed, dict):
        return parsed
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(txt):
        if ch != '{':
            continue
        try:
            obj, _ = decoder.raw_decode(txt[idx:])
        except ValueError:
            continue
        if isinstance(obj, dict):
            return obj
    raise ValueError('JSON-объект не найден в ответе модели')


class LLMExtractorClient:
    """Адаптер прямых API LLM-провайдеров (openai_compat, google, anthropic) для структурной экстракции."""

    _SYSTEM_PROMPT = (
        "Ты — квантовый аналитик рынка. Извлеки строго валидный JSON по схеме ExtractedEventPayload "
        "из новости или расшифровки видео. Запрещено выдумывать тикеры и цены, которых нет в тексте.\n"
        "Поля JSON:\n"
        "- topic: одно из ['macro_rates','geopolitics','etf_regulation','exchange_flow','hack_exploit','narrative_hype','technical_call','other']\n"
        "- sentiment: 'BULLISH' | 'BEARISH' | 'NEUTRAL'\n"
        "- sentiment_score: число от -1.0 до 1.0\n"
        "- importance: целое 1..5\n"
        "- horizon_tag: 'intraday' | 'swing' | 'macro'\n"
        "- event_date_mentioned: 'YYYY-MM-DD' или null\n"
        "- summary_ru: 1-2 сжатых предложения по фактам на русском без воды\n"
        "- claims: список объектов {asset (тикер BTC/ETH/SOL или GLOBAL), stance ('BULLISH'|'BEARISH'|'NEUTRAL'), "
        "claim_type ('direction_call'|'target_level'|'risk_warning'|'macro_driver'|'onchain_flow'), "
        "entry_zone_usd (float|null), target_price_usd (float|null), invalidation_price_usd (float|null), "
        "horizon_hours (int), confidence (0..1), quote (точная цитата до 250 симв.)}.\n"
        "Верни ТОЛЬКО JSON без markdown и пояснений."
    )

    @classmethod
    def resolve_runtime_config(cls, force_llm: bool = False) -> dict:
        """Определяет доступный прямой API-провайдер, соблюдая политику quant_local."""
        env_backend = str(os.getenv('NAUTILUS_LLM_EXTRACTOR_BACKEND') or '').strip().lower()
        env_model = str(os.getenv('NAUTILUS_LLM_EXTRACTOR_MODEL') or '').strip()
        env_key = str(os.getenv('NAUTILUS_LLM_EXTRACTOR_API_KEY') or '').strip()
        env_base_url = str(os.getenv('NAUTILUS_LLM_EXTRACTOR_BASE_URL') or '').strip()

        from apps.decision.advisor import NautilusAdvisorService

        try:
            adv_cfg = NautilusAdvisorService.get_config(mask_secret=False)
        except Exception:
            adv_cfg = {'backend': 'quant_local', 'model': '', 'base_url': '', 'api_key': ''}

        adv_backend = str(adv_cfg.get('backend') or 'quant_local').strip().lower()

        if env_backend:
            if env_backend not in LLM_BACKENDS:
                return {'enabled': False, 'backend': 'rules', 'model': '', 'reason': f'unsupported_backend:{env_backend}'}
            backend = env_backend
        else:
            if adv_backend == 'quant_local' and not force_llm:
                return {'enabled': False, 'backend': 'rules', 'model': '', 'reason': 'quant_local_policy'}
            if adv_backend not in LLM_BACKENDS:
                return {'enabled': False, 'backend': 'rules', 'model': '', 'reason': f'unsupported_backend:{adv_backend}'}
            backend = adv_backend

        api_key = env_key or str(adv_cfg.get('api_key') or '').strip()
        base_url = env_base_url or str(adv_cfg.get('base_url') or '').strip()
        model = env_model or str(adv_cfg.get('model') or '').strip()

        if backend in CLI_LLM_BACKENDS:
            # CLI-провайдер советника: ключ и base_url не нужны, модель берётся
            # из настроек Советника. Раньше такие бэкенды отбрасывались, и кнопка
            # «Переразобрать LLM» сообщала «провайдер не настроен» при рабочем
            # советнике на opencode.
            return {
                'enabled': True,
                'backend': backend,
                'model': model,
                'api_key': '',
                'base_url': '',
                'reason': 'cli_configured',
                'cli': True,
            }

        if backend == 'google':
            api_key = api_key or str(os.getenv('GEMINI_API_KEY') or '').strip()
            model = model or 'gemini-2.5-flash'
            if not api_key:
                return {'enabled': False, 'backend': 'rules', 'model': '', 'reason': 'missing_google_api_key'}
        elif backend == 'anthropic':
            api_key = api_key or str(os.getenv('ANTHROPIC_API_KEY') or '').strip()
            model = model or 'claude-3-5-haiku-20241022'
            if not api_key:
                return {'enabled': False, 'backend': 'rules', 'model': '', 'reason': 'missing_anthropic_api_key'}
        elif backend == 'openai_compat':
            api_key = api_key or str(os.getenv('OPENAI_API_KEY') or '').strip()
            base_url = base_url or 'https://api.openai.com/v1'
            model = model or 'gpt-4o-mini'
            is_local_url = any(h in base_url.lower() for h in ('localhost', '127.0.0.1', 'ollama', 'host.docker.internal'))
            if not api_key and not is_local_url:
                return {'enabled': False, 'backend': 'rules', 'model': '', 'reason': 'missing_openai_api_key'}

        return {
            'enabled': True,
            'backend': backend,
            'model': model,
            'api_key': api_key,
            'base_url': base_url,
            'reason': 'configured',
        }

    @classmethod
    def status_summary(cls) -> dict:
        cfg = cls.resolve_runtime_config(force_llm=False)
        if cfg['enabled']:
            return {
                'mode': 'llm',
                'backend': cfg['backend'],
                'model': cfg['model'],
                'label': f"LLM: {cfg['model']}",
            }
        return {
            'mode': 'rules',
            'backend': 'rules',
            'model': '',
            'label': 'Rule Baseline',
            'reason': cfg.get('reason', ''),
        }

    @classmethod
    def _call_openai_compat(cls, cfg: dict, user_prompt: str) -> str:
        from apps.decision.llm_client import chat_completions_with_fallback, fallback_models

        base_url = (cfg.get('base_url') or 'https://api.openai.com/v1').rstrip('/')
        # Фолбэк по моделям: каталог облачных моделей мигает, «рассуждающие»
        # модели отдают пустой контент при малом лимите — перебираем цепочку.
        return chat_completions_with_fallback(
            base_url,
            cfg.get('api_key') or '',
            fallback_models(cfg.get('model') or ''),
            [
                {'role': 'system', 'content': cls._SYSTEM_PROMPT},
                {'role': 'user', 'content': user_prompt},
            ],
            temperature=0.1,
            response_format={'type': 'json_object'},
            timeout_sec=45,
        )

    @classmethod
    def _call_google(cls, cfg: dict, user_prompt: str) -> str:
        from google import genai

        client = genai.Client(api_key=cfg['api_key'])
        resp = client.models.generate_content(
            model=cfg['model'],
            contents=user_prompt,
            config={
                'system_instruction': cls._SYSTEM_PROMPT,
                'temperature': 0.1,
                'response_mime_type': 'application/json',
                'max_output_tokens': 1400,
            },
        )
        return str(getattr(resp, 'text', '') or '').strip()

    @classmethod
    def _call_anthropic(cls, cfg: dict, user_prompt: str) -> str:
        from anthropic import Anthropic

        client = Anthropic(api_key=cfg['api_key'])
        msg = client.messages.create(
            model=cfg['model'],
            max_tokens=1400,
            temperature=0.1,
            system=cls._SYSTEM_PROMPT,
            messages=[{'role': 'user', 'content': user_prompt}],
        )
        return str(msg.content[0].text or '').strip()

    @classmethod
    def _call_cli(cls, cfg: dict, user_prompt: str) -> str:
        """Вызов CLI-провайдера советника (opencode/hermes) с тем же JSON-заданием.

        Советник может быть настроен на CLI-бэкенд, где нет API-ключа. Раньше
        такой конфиг считался «не настроенным», хотя советник работал.
        """
        from apps.decision import advisor

        prompt = f"{cls._SYSTEM_PROMPT}\n\n{user_prompt}"
        model = str(cfg.get('model') or '')
        if cfg['backend'] == 'opencode_cli':
            return advisor._call_opencode_cli(
                prompt,
                model=model,
                instruction=(
                    'Прочитай приложенный файл и верни ТОЛЬКО валидный JSON по схеме '
                    'из него, без markdown, пояснений и рассуждений.'
                ),
            )
        if cfg['backend'] == 'agy_cli':
            return advisor._call_agy_cli(
                (
                    f"{prompt}\n\nВерни ТОЛЬКО валидный JSON по схеме выше, "
                    "без markdown, пояснений и рассуждений."
                ),
                model=model,
            )
        return advisor._call_hermes_cli(prompt, model=model)

    @classmethod
    def extract(
        cls,
        title: str,
        text: str,
        source_label: str = '',
        published_iso: str = '',
        force_llm: bool = False,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> tuple[ExtractedEventPayload, str, str]:
        """Возвращает (ExtractedEventPayload, mode='llm'|'rules', model_name)."""
        cfg = cls.resolve_runtime_config(force_llm=force_llm)
        if not cfg['enabled']:
            raise RuntimeError(f"LLM extractor disabled: {cfg.get('reason')}")

        norm_text = prepare_text_for_llm(title, text, max_chars=6000)
        user_prompt = (
            f"Источник: {source_label or 'unknown'}\n"
            f"Дата публикации (UTC): {published_iso or 'unknown'}\n\n"
            f"{norm_text}"
        )

        caller = {
            'openai_compat': cls._call_openai_compat,
            'google': cls._call_google,
            'anthropic': cls._call_anthropic,
            'opencode_cli': cls._call_cli,
            'hermes_cli': cls._call_cli,
            'agy_cli': cls._call_cli,
        }[cfg['backend']]

        last_exc: Exception | None = None
        for attempt in range(3):
            try:
                raw_out = caller(cfg, user_prompt)
                parsed_json = _parse_json_payload(raw_out)
                payload = ExtractedEventPayload.model_validate(parsed_json)
                return payload, 'llm', str(cfg['model'])
            except urllib.error.HTTPError as exc:
                last_exc = exc
                if exc.code == 429 and attempt < 2:
                    sleep_fn(min(8.0, 1.5 * (2 ** attempt)))
                    continue
                break
            except Exception as exc:
                last_exc = exc
                if ('429' in str(exc) or 'rate' in str(exc).lower()) and attempt < 2:
                    sleep_fn(min(8.0, 1.5 * (2 ** attempt)))
                    continue
                break

        raise RuntimeError(f"LLM extraction failed ({cfg['backend']}): {last_exc}")


class EventExtractionService:
    """Координатор извлечения событий из документов RAG, GeopoliticalEvent и MacroSeriesPoint."""

    _MACRO_EVENT_RULES: dict[str, tuple[str, float, str]] = {
        'VIXCLS': ('Индекс страха VIX', 25.0, 'BEARISH'),
        'DTWEXBGS': ('Индекс доллара DXY', 1.2, 'BEARISH'),
        'DCOILWTICO': ('Нефть WTI', 4.5, 'BEARISH'),
        'DGS10': ('Доходность US 10Y', 0.15, 'BEARISH'),
        'FEDFUNDS': ('Ставка ФРС (FEDFUNDS)', 0.20, 'BEARISH'),
        'CRYPTO_FNG': ('Crypto Fear & Greed', 15.0, 'NEUTRAL'),
    }

    @classmethod
    def _doc_external_key(cls, doc: dict) -> tuple[str, str, str]:
        doc_id = str(doc.get('id') or '')
        cat = str(doc.get('category') or '').lower()
        if cat == 'influencer' or doc.get('video_id'):
            vid = str(doc.get('video_id') or '').strip()
            if not vid:
                m = re.search(r'_\[([^\]]+)\]_', doc_id)
                vid = m.group(1) if m else hashlib.sha256(doc_id.encode('utf-8')).hexdigest()[:16]
            src_id = str(doc.get('source_id') or doc.get('source') or 'youtube').strip()[:64]
            return f"yt:{vid}"[:128], 'youtube', src_id
        if cat == 'news' or doc_id.startswith('news:'):
            basis = str(doc.get('url') or '').strip() or f"{doc.get('source')}:{doc.get('title')}"
            digest = hashlib.sha256(basis.encode('utf-8')).hexdigest()[:24]
            src_id = str(doc.get('source_id') or doc.get('source') or 'rss').strip()[:64]
            return f"rss:{digest}", 'rss', src_id
        return '', '', ''

    @classmethod
    def _resolve_doc_published_at(cls, doc: dict) -> tuple[datetime, str]:
        prec = str(doc.get('date_precision') or '')
        parsed = parse_doc_datetime(doc.get('published_at') or doc.get('date'))
        if parsed is not None:
            if not prec:
                prec = 'exact' if len(str(doc.get('published_at') or '')) > 12 else 'day'
            return parsed, prec
        return dj_tz.now(), 'approx'

    @classmethod
    def _save_event_and_claims(
        cls,
        *,
        external_key: str,
        source_id: str,
        source_kind: str,
        source_label: str,
        doc_id: str,
        url: str,
        title: str,
        published_at: datetime,
        date_precision: str,
        content_hash: str,
        payload: ExtractedEventPayload,
        extractor_mode: str,
        extractor_model: str,
        warnings: list[str],
        event_time: datetime | None = None,
    ) -> TimelineEvent:
        parsed_ev_time = event_time
        if parsed_ev_time is None and payload.event_date_mentioned and _DATE_YMD_RE.match(payload.event_date_mentioned):
            try:
                parsed_ev_time = datetime.strptime(payload.event_date_mentioned, '%Y-%m-%d').replace(tzinfo=timezone.utc)
            except ValueError:
                parsed_ev_time = None
        if parsed_ev_time is None:
            parsed_ev_time = published_at

        assets = list(dict.fromkeys([c.asset for c in payload.claims])) or ['GLOBAL']
        raw_meta = {
            'warnings': warnings,
            'event_date_mentioned': payload.event_date_mentioned,
            'claims_count': len(payload.claims),
        }

        with transaction.atomic():
            ev, _ = TimelineEvent.objects.update_or_create(
                external_key=external_key[:128],
                defaults={
                    'source_id': source_id[:64],
                    'source_kind': source_kind,
                    'source_label': source_label[:120],
                    'doc_id': doc_id[:255],
                    'url': url[:500],
                    'title': (title or external_key)[:320],
                    'summary': payload.summary_ru,
                    'event_time': parsed_ev_time,
                    'published_at': published_at,
                    'date_precision': date_precision,
                    'content_hash': content_hash,
                    'topic': payload.topic,
                    'sentiment': payload.sentiment,
                    'sentiment_score': float(payload.sentiment_score),
                    'importance': int(payload.importance),
                    'horizon_tag': payload.horizon_tag,
                    'assets_json': assets,
                    'extractor_mode': extractor_mode,
                    'extractor_model': extractor_model[:80],
                    'extracted_json': raw_meta,
                },
            )
            ev.claims.all().delete()
            claim_objs = [
                AssetClaim(
                    event=ev,
                    source_id=source_id[:64],
                    asset=c.asset[:16],
                    stance=c.stance,
                    claim_type=c.claim_type,
                    confidence=float(c.confidence),
                    entry_zone_usd=c.entry_zone_usd,
                    target_price_usd=c.target_price_usd,
                    invalidation_price_usd=c.invalidation_price_usd,
                    horizon_hours=int(c.horizon_hours),
                    quote=c.quote[:400],
                    published_at=published_at,
                )
                for c in payload.claims
            ]
            if claim_objs:
                AssetClaim.objects.bulk_create(claim_objs)
        return ev

    @classmethod
    def extract_pending(
        cls,
        *,
        source_kinds: tuple[str, ...] | None = None,
        use_llm: bool | None = None,
        upgrade_to_llm: bool = False,
        batch_size: int = 30,
        progress_cb=None,
        since: datetime | None = None,
        until: datetime | None = None,
        external_keys: list[str] | None = None,
        source_ids: list[str] | None = None,
        newest_first: bool = False,
    ) -> dict:
        """Извлекает новые/обновлённые события из YouTube, RSS, GDELT и MacroSeriesPoint.

        since/until ограничивают период публикации, external_keys — конкретные
        события, source_ids — конкретные источники, newest_first — порядок
        «сначала свежие». batch_size остаётся лимитом LLM-вызовов: остальные
        документы проходят по правилам.
        """
        want_kinds = set(source_kinds or ('youtube', 'rss', 'geo', 'macro'))
        llm_cfg = LLMExtractorClient.resolve_runtime_config(force_llm=bool(use_llm))
        llm_active = llm_cfg['enabled'] if use_llm is None else (bool(use_llm) and llm_cfg['enabled'])
        wanted_keys = {str(k) for k in (external_keys or []) if str(k).strip()} or None
        wanted_sources = {str(s) for s in (source_ids or []) if str(s).strip()} or None

        created_or_updated = 0
        skipped = 0
        llm_used = 0
        llm_attempts = 0
        rule_used = 0
        errors: list[str] = []
        # Ошибка уровня провайдера (лимит, баланс, ключ, модель) не зависит от
        # конкретного события: повторять её для каждого документа бессмысленно.
        fatal_llm_error = ''

        # 1. Global RSS & YouTube docs (strictly excluding private notes & uploaded files)
        if want_kinds & {'youtube', 'rss'}:
            docs = KnowledgeRAGService.list_documents(user=None)
            eligible: list[tuple[dict, str, str, str, datetime, str]] = []
            for doc in docs:
                ext_key, kind, src_id = cls._doc_external_key(doc)
                if not ext_key or kind not in want_kinds:
                    continue
                if wanted_keys is not None and ext_key not in wanted_keys:
                    continue
                if wanted_sources is not None and src_id not in wanted_sources:
                    continue
                published_at, date_prec = cls._resolve_doc_published_at(doc)
                if since is not None and published_at < since:
                    continue
                if until is not None and published_at > until:
                    continue
                eligible.append((doc, ext_key, kind, src_id, published_at, date_prec))
            if newest_first:
                eligible.sort(key=lambda item: item[4], reverse=True)

            existing_map = {
                ev.external_key: (ev.content_hash, ev.extractor_mode)
                for ev in TimelineEvent.objects.filter(
                    external_key__in=[e[1] for e in eligible]
                )
            }

            llm_budget = max(1, int(batch_size or 30))
            total_el = len(eligible)
            for idx, (doc, ext_key, kind, src_id, published_at, date_prec) in enumerate(eligible, start=1):
                title = str(doc.get('title') or '').strip()
                text = str(doc.get('text') or '').strip()
                content_hash = hashlib.sha256(f"{title}\n{text}".encode('utf-8')).hexdigest()
                prev = existing_map.get(ext_key)

                if prev is not None and prev[0] == content_hash:
                    if not (
                        upgrade_to_llm and llm_active and prev[1] == 'rules'
                        and llm_attempts < llm_budget and not fatal_llm_error
                    ):
                        skipped += 1
                        continue

                source_label = str(doc.get('source') or src_id)
                is_macro = any(h in source_label.lower() for h in ('eia ', 'federal reserve', 'oilprice', 'fred'))

                mode = 'rules'
                model_name = ''
                payload: ExtractedEventPayload | None = None

                if llm_active and llm_attempts < llm_budget and not fatal_llm_error:
                    llm_attempts += 1
                    try:
                        payload, mode, model_name = LLMExtractorClient.extract(
                            title=title,
                            text=text,
                            source_label=source_label,
                            published_iso=published_at.isoformat(),
                            force_llm=bool(use_llm),
                        )
                        llm_used += 1
                    except Exception as exc:
                        logger.warning("LLM extraction fallback to rules for %s: %s", ext_key, exc)
                        errors.append(f"{ext_key}: {str(exc)[:120]}")
                        payload = None
                        if _is_fatal_llm_error(exc):
                            fatal_llm_error = str(exc)
                            logger.error(
                                "LLM-провайдер недоступен, переразбор остановлен: %s", exc,
                            )

                if payload is None:
                    payload = RuleBasedExtractor.extract(
                        title=title,
                        text=text,
                        source_label=source_label,
                        published_at=published_at,
                        is_macro_source=is_macro,
                    )
                    mode = 'rules'
                    model_name = ''
                    rule_used += 1

                sanitized, warnings = ground_and_sanitize_payload(payload, title, text, published_at=published_at)
                cls._save_event_and_claims(
                    external_key=ext_key,
                    source_id=src_id,
                    source_kind=kind,
                    source_label=source_label,
                    doc_id=str(doc.get('id') or ''),
                    url=str(doc.get('url') or ''),
                    title=title,
                    published_at=published_at,
                    date_precision=date_prec,
                    content_hash=content_hash,
                    payload=sanitized,
                    extractor_mode=mode,
                    extractor_model=model_name,
                    warnings=warnings,
                )
                created_or_updated += 1
                if progress_cb is not None:
                    try:
                        progress_cb(idx, total_el)
                    except Exception:
                        pass
                # Провайдер недоступен — дальше идти нет смысла: остальные
                # документы дадут ту же ошибку.
                if fatal_llm_error:
                    break

        # 2. GeopoliticalEvent import (always fast rule-level)
        if 'geo' in want_kinds:
            from apps.market_data.models import GeopoliticalEvent

            geo_rows = list(GeopoliticalEvent.objects.order_by('-published_at')[:400])
            existing_geo = set(
                TimelineEvent.objects.filter(source_kind='geo').values_list('external_key', flat=True)
            )
            for geo in geo_rows:
                ext_key = f"geo:{geo.external_id}"[:128]
                if ext_key in existing_geo:
                    skipped += 1
                    continue
                pub = geo.published_at
                if dj_tz.is_naive(pub):
                    pub = pub.replace(tzinfo=timezone.utc)
                tone = float(geo.tone) if geo.tone is not None else -1.5
                sev = max(1, min(5, int(geo.severity or 2)))
                sent = 'BEARISH' if (tone < -1.0 or sev >= 4) else ('BULLISH' if tone > 1.5 else 'NEUTRAL')
                score = -min(1.0, sev * 0.2) if sent == 'BEARISH' else (0.3 if sent == 'BULLISH' else 0.0)
                payload = ExtractedEventPayload(
                    topic='geopolitics',
                    sentiment=sent,
                    sentiment_score=score,
                    importance=sev,
                    horizon_tag='macro',
                    event_date_mentioned=geo.event_date.isoformat(),
                    summary_ru=(geo.summary or geo.title)[:1000],
                    claims=[
                        ExtractedClaimPayload(
                            asset='GLOBAL',
                            stance=sent,
                            claim_type='macro_driver',
                            horizon_hours=168,
                            confidence=min(0.9, 0.45 + sev * 0.08),
                            quote=geo.title[:380],
                        )
                    ],
                )
                c_hash = hashlib.sha256(f"{geo.title}\n{geo.summary}\n{sev}".encode('utf-8')).hexdigest()
                cls._save_event_and_claims(
                    external_key=ext_key,
                    source_id=(geo.source or 'gdelt')[:64],
                    source_kind='geo',
                    source_label=(geo.source or 'GDELT').upper(),
                    doc_id=f"geo:{geo.id}",
                    url=geo.url or '',
                    title=geo.title,
                    published_at=pub,
                    date_precision='day',
                    content_hash=c_hash,
                    payload=payload,
                    extractor_mode='rules',
                    extractor_model='',
                    warnings=[],
                    event_time=datetime(
                        geo.event_date.year, geo.event_date.month, geo.event_date.day, tzinfo=timezone.utc
                    ),
                )
                created_or_updated += 1
                rule_used += 1

        # 3. Significant MacroSeriesPoint shifts
        if 'macro' in want_kinds:
            from apps.market_data.models import MacroSeriesPoint

            existing_macro = set(
                TimelineEvent.objects.filter(source_kind='macro').values_list('external_key', flat=True)
            )
            for code, (label, threshold, default_stance) in cls._MACRO_EVENT_RULES.items():
                pts = list(
                    MacroSeriesPoint.objects.filter(series_code=code)
                    .order_by('observation_date')
                    .values_list('observation_date', 'published_at', 'value', 'source')
                )
                if len(pts) < 2:
                    continue
                for i in range(1, len(pts)):
                    obs_d, pub_at, val_dec, src_str = pts[i]
                    prev_val = float(pts[i - 1][2])
                    cur_val = float(val_dec)
                    ext_key = f"macro:{code}:{obs_d.isoformat()}"
                    if ext_key in existing_macro:
                        continue
                    diff = cur_val - prev_val
                    pct = ((cur_val - prev_val) / prev_val * 100.0) if prev_val else 0.0
                    triggered = False
                    if code == 'VIXCLS' and (cur_val >= threshold and prev_val < threshold or abs(pct) >= 12.0):
                        triggered = True
                    elif code == 'DCOILWTICO' and abs(pct) >= threshold:
                        triggered = True
                    elif code == 'DTWEXBGS' and abs(pct) >= threshold:
                        triggered = True
                    elif code in ('DGS10', 'FEDFUNDS') and abs(diff) >= threshold:
                        triggered = True
                    elif code == 'CRYPTO_FNG' and (cur_val <= 20 or cur_val >= 80) and abs(diff) >= 8.0:
                        triggered = True
                    if not triggered:
                        continue

                    pub = pub_at
                    if dj_tz.is_naive(pub):
                        pub = pub.replace(tzinfo=timezone.utc)
                    if code == 'CRYPTO_FNG':
                        sent = 'BEARISH' if cur_val <= 20 else 'BULLISH'
                    elif code in ('VIXCLS', 'DTWEXBGS', 'DCOILWTICO', 'DGS10', 'FEDFUNDS'):
                        sent = default_stance if diff > 0 else 'BULLISH'
                    else:
                        sent = 'NEUTRAL'
                    score = -0.55 if sent == 'BEARISH' else (0.55 if sent == 'BULLISH' else 0.0)
                    title = f"{label}: {cur_val:.2f} ({pct:+.1f}% за шаг)"
                    payload = ExtractedEventPayload(
                        topic='macro_rates',
                        sentiment=sent,
                        sentiment_score=score,
                        importance=3,
                        horizon_tag='macro',
                        event_date_mentioned=obs_d.isoformat(),
                        summary_ru=f"Сдвиг макро-серии {code} ({label}): значение {cur_val:.2f}, изменение {diff:+.2f} ({pct:+.1f}%).",
                        claims=[
                            ExtractedClaimPayload(
                                asset='GLOBAL',
                                stance=sent,
                                claim_type='macro_driver',
                                horizon_hours=168,
                                confidence=0.68,
                                quote=title,
                            )
                        ],
                    )
                    c_hash = hashlib.sha256(f"{ext_key}:{cur_val}".encode('utf-8')).hexdigest()
                    cls._save_event_and_claims(
                        external_key=ext_key,
                        source_id=str(src_str or 'fred').lower()[:64],
                        source_kind='macro',
                        source_label=label,
                        doc_id=ext_key,
                        url='',
                        title=title,
                        published_at=pub,
                        date_precision='day',
                        content_hash=c_hash,
                        payload=payload,
                        extractor_mode='rules',
                        extractor_model='',
                        warnings=[],
                        event_time=datetime(obs_d.year, obs_d.month, obs_d.day, tzinfo=timezone.utc),
                    )
                    created_or_updated += 1
                    rule_used += 1

        return {
            'processed': created_or_updated,
            'skipped': skipped,
            'llm_used': llm_used,
            'llm_attempts': llm_attempts,
            'rule_used': rule_used,
            'extractor_status': LLMExtractorClient.status_summary(),
            'fatal_llm_error': fatal_llm_error,
            'errors': errors[:10],
        }

    @classmethod
    def reextract_llm(
        cls,
        batch_size: int = 30,
        progress_cb=None,
        source_kinds: tuple[str, ...] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        external_keys: list[str] | None = None,
        source_ids: list[str] | None = None,
        newest_first: bool = True,
    ) -> dict:
        """Явный запуск LLM-переразбора существующих событий.

        Объём задаёт вызывающий: batch_size — сколько событий пройдёт через LLM,
        since/until — период публикации, external_keys — конкретные события,
        source_ids — конкретные источники.
        """
        cfg = LLMExtractorClient.resolve_runtime_config(force_llm=True)
        if not cfg['enabled']:
            raise ValueError(
                "LLM-провайдер не настроен. В настройках Советника выберите "
                "OpenAI-compat / Gemini / Anthropic / OpenCode CLI / Hermes CLI."
            )
        return cls.extract_pending(
            source_kinds=source_kinds or ('youtube', 'rss'),
            use_llm=True,
            upgrade_to_llm=True,
            batch_size=batch_size,
            progress_cb=progress_cb,
            since=since,
            until=until,
            external_keys=external_keys,
            source_ids=source_ids,
            newest_first=newest_first,
        )
