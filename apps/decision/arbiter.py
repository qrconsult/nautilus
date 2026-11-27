"""RAG-aware Signal Arbiter: combines technical signals, influencer bias, and RSS/macro RAG (keyless)."""

from __future__ import annotations

from apps.decision.influencer_context import InfluencerContextService
from apps.decision.rag import KnowledgeRAGService

HIGH_MACRO_KEYWORDS = (
    'фрс', 'fed', 'fomc', 'ставка', 'ставку', 'cpi', 'инфляц',
    'войн', 'конфликт', 'санкц', 'sec', 'взлом', 'hack', 'дефолт',
)


def _compact_fundamental(snapshot: dict | None) -> dict | None:
    if not isinstance(snapshot, dict) or not snapshot.get('available'):
        return None
    return {
        'macro_regime': snapshot.get('macro_regime', 'UNKNOWN'),
        'stress_score': snapshot.get('stress_score'),
        'is_fresh': bool(snapshot.get('is_fresh')),
        'oil_shock': (snapshot.get('oil_shock') or {}).get('status', 'UNKNOWN'),
        'geo_stress': (snapshot.get('geo_stress') or {}).get('level', 'UNKNOWN'),
        'summary_line': snapshot.get('summary_line', ''),
    }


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
        fundamental_snapshot: dict | None = None,
    ) -> dict:
        action = str((signal or {}).get('action') or 'HOLD').upper()
        symbol = str((signal or {}).get('pair') or '')
        base = symbol.split('/')[0].upper() if symbol else ''

        if influencer_ctx is None:
            try:
                influencer_ctx = InfluencerContextService.get_recent_context(limit=10)
            except Exception:
                influencer_ctx = {}

        if fundamental_snapshot is None:
            try:
                from apps.decision.fundamentals import FundamentalRegimeService

                fundamental_snapshot = FundamentalRegimeService.get_snapshot()
            except Exception:
                fundamental_snapshot = None

        compact_fund = _compact_fundamental(fundamental_snapshot)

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
                'fundamental_regime': compact_fund,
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
            reasons.append("Встречный новостной/блогерский фон: сигнал LONG против медвежьего настроения (размер лота снижен).")
        elif action == 'SHORT' and bias == 'BULLISH':
            penalty += 1
            reasons.append("Встречный новостной/блогерский фон: сигнал SHORT против бычьего настроения (размер лота снижен).")
        elif (action == 'LONG' and bias == 'BULLISH') or (action == 'SHORT' and bias == 'BEARISH'):
            bias_ru = 'бычий' if bias == 'BULLISH' else 'медвежий'
            reasons.append(f"Новостной и обзорный фон ({bias_ru}) подтверждает направление {action}.")

        # 2. Fundamental regime check (replaces RAG macro keywords when fresh & available)
        use_fundamental = bool(
            isinstance(fundamental_snapshot, dict)
            and fundamental_snapshot.get('available')
            and fundamental_snapshot.get('is_fresh')
        )
        if use_fundamental:
            oil_status = str(((fundamental_snapshot.get('oil_shock') or {}).get('status')) or 'UNKNOWN').upper()
            geo_level = str(((fundamental_snapshot.get('geo_stress') or {}).get('level')) or 'UNKNOWN').upper()
            macro_regime = str(fundamental_snapshot.get('macro_regime') or 'UNKNOWN').upper()

            if oil_status == 'SPIKE_UP' or geo_level == 'HIGH':
                penalty += 1
                shock_parts = []
                if oil_status == 'SPIKE_UP':
                    shock_parts.append('нефтяной шок (SPIKE_UP)')
                if geo_level == 'HIGH':
                    shock_parts.append('высокий геополитический стресс (HIGH)')
                reasons.append(f"Фундаментальный риск ({', '.join(shock_parts)}): снижение объёма для {action}.")
            elif macro_regime == 'RISK_OFF' and action == 'LONG':
                penalty += 1
                reasons.append("Макро-режим RISK_OFF: повышенный риск для LONG.")
        else:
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
                reasons.append("Противоречий по новостям, макро-фону и ставке финансирования (funding) не выявлено.")

        return {
            'verdict': verdict,
            'label': label,
            'size_multiplier': mult,
            'risk_level': risk_level,
            'reasons': reasons,
            'fundamental_regime': compact_fund,
            'rag_hits': [
                {'title': h.get('title', ''), 'source': h.get('source', ''), 'date': h.get('date', '')}
                for h in rag_hits[:rag_limit]
            ],
        }
