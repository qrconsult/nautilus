"""RAG-aware Signal Arbiter: combines technical signals, influencer bias, and RSS/macro RAG (keyless)."""

from __future__ import annotations

from apps.decision.influencer_context import InfluencerContextService
from apps.decision.rag import KnowledgeRAGService

HIGH_MACRO_KEYWORDS = (
    'фрс', 'fed', 'fomc', 'ставка', 'ставку', 'cpi', 'инфляц',
    'войн', 'конфликт', 'санкц', 'sec', 'взлом', 'hack', 'дефолт',
)


class SignalArbiter:
    """
    Детерминированный риск-арбитр поверх Базы знаний (RAG) и контекста инфлюенсеров.
    Работает без API-ключей LLM: оценивает конфликт направления, макро-риски и
    рекомендует множитель размера позиции (1.0x / 0.5x / 0.0x).
    """

    @classmethod
    def evaluate(
        cls,
        signal: dict,
        influencer_ctx: dict | None = None,
        rag_limit: int = 3,
    ) -> dict:
        action = str((signal or {}).get('action') or 'HOLD').upper()
        symbol = str((signal or {}).get('pair') or '')
        base = symbol.split('/')[0].upper() if symbol else ''

        if influencer_ctx is None:
            try:
                influencer_ctx = InfluencerContextService.get_recent_context(limit=10)
            except Exception:
                influencer_ctx = {}

        rag_query = f"{base} ФРС ставка риск".strip()
        try:
            rag = KnowledgeRAGService.search(rag_query, limit=rag_limit)
            rag_hits = rag.get('results') or []
        except Exception:
            rag_hits = []

        if action not in ('LONG', 'SHORT'):
            return {
                'verdict': 'HOLD',
                'label': 'Ожидание сигнала',
                'size_multiplier': 0.0,
                'risk_level': 'LOW',
                'reasons': ['Технического сигнала на вход сейчас нет.'],
                'rag_hits': [
                    {'title': h.get('title', ''), 'source': h.get('source', ''), 'date': h.get('date', '')}
                    for h in rag_hits[:rag_limit]
                ],
            }

        bias = str((influencer_ctx or {}).get('bias') or 'UNKNOWN').upper()
        risk_flags = list((influencer_ctx or {}).get('risk_flags') or [])
        metrics = (signal or {}).get('metrics') or {}
        funding_pct = float(metrics.get('funding_rate_pct') or 0.0)

        reasons: list[str] = []
        penalty = 0

        # 1. Bias alignment check
        if action == 'LONG' and bias == 'BEARISH':
            penalty += 1
            reasons.append("Конфликт уклона: сигнал LONG против медвежьего фона инфлюенсеров.")
        elif action == 'SHORT' and bias == 'BULLISH':
            penalty += 1
            reasons.append("Конфликт уклона: сигнал SHORT против бычьего фона инфлюенсеров.")
        elif (action == 'LONG' and bias == 'BULLISH') or (action == 'SHORT' and bias == 'BEARISH'):
            reasons.append(f"Уклон инфлюенсеров ({bias}) подтверждает направление {action}.")

        # 2. Macro / news risk check from RAG hits and influencer risk flags
        macro_mentions = []
        for h in rag_hits:
            blob = f"{h.get('title', '')} {h.get('snippet', '')}".lower()
            for kw in HIGH_MACRO_KEYWORDS:
                if kw in blob:
                    macro_mentions.append(h.get('title', '')[:60])
                    break
        if risk_flags or macro_mentions:
            penalty += 1
            flag_txt = ', '.join(risk_flags[:3]) if risk_flags else ', '.join(macro_mentions[:2])
            reasons.append(f"Повышенный макро/новостной риск в RAG: {flag_txt}.")

        # 3. Extreme funding crowding check against signal side
        if action == 'LONG' and funding_pct >= 0.05:
            penalty += 1
            reasons.append(f"Перегретый положительный funding ({funding_pct:.4f}%) для LONG.")
        elif action == 'SHORT' and funding_pct <= -0.05:
            penalty += 1
            reasons.append(f"Перегретый отрицательный funding ({funding_pct:.4f}%) для SHORT.")

        if penalty >= 3:
            verdict, label, mult, risk_level = 'VETO', 'Пропустить (VETO)', 0.0, 'HIGH'
        elif penalty >= 1:
            verdict, label, mult, risk_level = 'REDUCE_50', 'Снизить объём ×0.5', 0.5, 'MEDIUM'
        else:
            verdict, label, mult, risk_level = 'APPROVE', 'Одобрено (100% лота)', 1.0, 'LOW'
            if not reasons:
                reasons.append("Конфликтов по RAG, новостям и фандингу не выявлено.")

        return {
            'verdict': verdict,
            'label': label,
            'size_multiplier': mult,
            'risk_level': risk_level,
            'reasons': reasons,
            'rag_hits': [
                {'title': h.get('title', ''), 'source': h.get('source', ''), 'date': h.get('date', '')}
                for h in rag_hits[:rag_limit]
            ],
        }
