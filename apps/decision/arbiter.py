"""RAG-aware Signal Arbiter V2: asset-scoped narrative, credibility, divergence, macro & strategy fit."""

from __future__ import annotations

import math
from datetime import timedelta

from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError
from django.utils import timezone

from apps.decision.influencer_context import InfluencerContextService
from apps.decision.rag import KnowledgeRAGService

HIGH_MACRO_KEYWORDS = (
    'фрс', 'fed', 'fomc', 'ставка', 'ставку', 'cpi', 'инфляц',
    'войн', 'конфликт', 'санкц', 'sec', 'взлом', 'hack', 'дефолт',
)


def _is_db_blocked_exc(exc: Exception) -> bool:
    return isinstance(exc, (DatabaseError, ImproperlyConfigured)) or (
        exc.__class__.__name__ == 'DatabaseOperationForbidden'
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


def _evaluate_asset_narrative_db(base_asset: str, regime: str) -> dict | None:
    """Asset-scoped & credibility-weighted narrative over last 72h (base=1.0, GLOBAL=0.6)."""
    if not base_asset:
        return None
    try:
        from apps.decision.credibility import SourceCredibilityService
        from apps.decision.models import TimelineEvent

        since = timezone.now() - timedelta(hours=72)
        events = list(
            TimelineEvent.objects.filter(published_at__gte=since).order_by('-published_at')[:120]
        )
        if not events:
            return None

        now_utc = timezone.now()
        num = 0.0
        den = 0.0
        matched = 0
        for ev in events:
            assets = {str(a).upper() for a in (ev.assets_json or []) if a}
            if base_asset in assets:
                scope_w = 1.0
                cred_asset = base_asset
            elif 'GLOBAL' in assets:
                scope_w = 0.6
                cred_asset = 'GLOBAL'
            else:
                continue
            cred = SourceCredibilityService.resolve_claim_weight(
                ev.source_id, cred_asset, regime=regime or 'ALL', horizon_hours=72
            )
            dt_h = max(0.0, (now_utc - ev.published_at).total_seconds() / 3600.0)
            w = float(ev.novelty_score or 1.0) * float(cred['effective_weight']) * math.exp(-dt_h / 36.0) * scope_w
            s_val = float(ev.sentiment_score or 0.0)
            if s_val == 0.0:
                s_val = 0.5 if ev.sentiment == 'BULLISH' else (-0.5 if ev.sentiment == 'BEARISH' else 0.0)
            num += s_val * w
            den += w
            matched += 1

        if matched == 0 or den <= 0:
            return None
        score = max(-1.0, min(1.0, num / den))
        bias = 'BULLISH' if score >= 0.18 else ('BEARISH' if score <= -0.18 else 'NEUTRAL')
        return {'bias': bias, 'score': round(score, 3), 'event_count': matched, 'asset': base_asset}
    except Exception as exc:
        if _is_db_blocked_exc(exc):
            return None
        return None


def _evaluate_divergence_db(base_asset: str) -> dict | None:
    if not base_asset:
        return None
    try:
        from apps.decision.models import DivergenceSnapshot

        cutoff = timezone.now() - timedelta(hours=24)
        snap = (
            DivergenceSnapshot.objects.filter(asset=base_asset, computed_at__gte=cutoff)
            .order_by('-computed_at')
            .first()
        )
        if snap is None:
            return None
        return {
            'pattern_code': snap.pattern_code,
            'divergence_index': float(snap.divergence_index),
            'narrative_score': float(snap.narrative_score),
            'derivatives_score': float(snap.derivatives_score),
            'macro_score': float(snap.macro_score),
            'explain': (snap.details_json or {}).get('explain', ''),
        }
    except Exception as exc:
        if _is_db_blocked_exc(exc):
            return None
        return None


def _evaluate_strategy_fit_db(account_id: int | None, strategy_name: str, macro_regime: str) -> dict | None:
    if not account_id or not strategy_name:
        return None
    try:
        from apps.execution.models import TradeProposal
        from apps.execution.outcome_evaluator import FINAL_OUTCOME_STATUSES, SignalOutcomeEvaluator

        qs = TradeProposal.objects.filter(
            account_id=account_id,
            outcome_is_final=True,
            outcome_status__in=FINAL_OUTCOME_STATUSES,
        )
        if macro_regime and macro_regime != 'UNKNOWN':
            reg_qs = qs.filter(macro_regime=macro_regime)
            if reg_qs.count() >= 5:
                qs = reg_qs

        matching = [
            p for p in qs.order_by('-created_at')[:120]
            if isinstance(p.signal, dict) and str(p.signal.get('strategy') or '') == strategy_name
        ]
        if not matching:
            return None
        summary = SignalOutcomeEvaluator.summarize(matching)
        n = int(summary.get('evaluated_count') or 0)
        return {
            'strategy': strategy_name,
            'macro_regime': macro_regime or 'ALL',
            'sample_size': n,
            'win_rate_pct': summary.get('win_rate_pct'),
            'avg_r': summary.get('avg_r'),
        }
    except Exception as exc:
        if _is_db_blocked_exc(exc):
            return None
        return None


class SignalArbiter:
    """
    Контекстный риск-арбитр поверх Базы знаний (RAG), событийного графа,
    точности источников, дивергенций и статистики стратегии.
    Новые слои (дивергенция + strategy_fit) дают не более +1 штрафа (REDUCE_50),
    и никогда не ставят VETO в одиночку.
    """

    @classmethod
    def evaluate(
        cls,
        signal: dict,
        influencer_ctx: dict | None = None,
        rag_limit: int = 3,
        fundamental_snapshot: dict | None = None,
        account=None,
        account_id: int | None = None,
        use_remote_embeddings: bool = True,
    ) -> dict:
        action = str((signal or {}).get('action') or 'HOLD').upper()
        symbol = str((signal or {}).get('pair') or '')
        base = symbol.split('/')[0].upper() if symbol else ''
        strategy_name = str((signal or {}).get('strategy') or '')
        resolved_account_id = getattr(account, 'id', None) or account_id

        if influencer_ctx is None:
            try:
                influencer_ctx = InfluencerContextService.get_recent_context(limit=10)
            except Exception:
                influencer_ctx = {}

        if fundamental_snapshot is None:
            try:
                from apps.decision.fundamentals import FundamentalRegimeService

                fundamental_snapshot = FundamentalRegimeService.get_snapshot()
            except Exception as exc:
                if _is_db_blocked_exc(exc):
                    fundamental_snapshot = None
                else:
                    fundamental_snapshot = None

        compact_fund = _compact_fundamental(fundamental_snapshot)
        macro_regime_val = str((fundamental_snapshot or {}).get('macro_regime') or 'UNKNOWN').upper()

        rag_query = f"{base} ФРС ставка риск".strip()
        try:
            if use_remote_embeddings:
                rag = KnowledgeRAGService.search(rag_query, limit=rag_limit)
            else:
                from apps.decision.vector_store import NoopEmbeddingProvider

                rag = KnowledgeRAGService.search(
                    rag_query, limit=rag_limit, embedding_provider=NoopEmbeddingProvider(),
                )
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
                'asset_narrative': None,
                'divergence': None,
                'strategy_fit': None,
                'rag_hits': [
                    {'title': h.get('title', ''), 'source': h.get('source', ''), 'date': h.get('date', '')}
                    for h in rag_hits[:rag_limit]
                ],
            }

        asset_narrative = _evaluate_asset_narrative_db(base, macro_regime_val)
        bias = str(
            (asset_narrative['bias'] if asset_narrative else None)
            or (influencer_ctx or {}).get('bias')
            or 'UNKNOWN'
        ).upper()
        risk_flags = list((influencer_ctx or {}).get('risk_flags') or [])
        metrics = (signal or {}).get('metrics') or {}
        funding_pct = float(metrics.get('funding_rate_pct') or 0.0)

        reasons: list[str] = []
        penalty = 0

        # 1. Bias alignment check (asset-scoped when TimelineEvent exists)
        scope_tag = f"по {base}" if asset_narrative else "новостной/блогерский"
        if action == 'LONG' and bias == 'BEARISH':
            penalty += 1
            reasons.append(f"Встречный фон ({scope_tag}): сигнал LONG против медвежьего настроения (размер лота снижен).")
        elif action == 'SHORT' and bias == 'BULLISH':
            penalty += 1
            reasons.append(f"Встречный фон ({scope_tag}): сигнал SHORT против бычьего настроения (размер лота снижен).")
        elif (action == 'LONG' and bias == 'BULLISH') or (action == 'SHORT' and bias == 'BEARISH'):
            bias_ru = 'бычий' if bias == 'BULLISH' else 'медвежий'
            reasons.append(f"Фон ({scope_tag}, {bias_ru}) подтверждает направление {action}.")

        # 2. Fundamental regime check (replaces RAG macro keywords when fresh & available)
        use_fundamental = bool(
            isinstance(fundamental_snapshot, dict)
            and fundamental_snapshot.get('available')
            and fundamental_snapshot.get('is_fresh')
        )
        if use_fundamental:
            oil_status = str(((fundamental_snapshot.get('oil_shock') or {}).get('status')) or 'UNKNOWN').upper()
            geo_level = str(((fundamental_snapshot.get('geo_stress') or {}).get('level')) or 'UNKNOWN').upper()

            if oil_status == 'SPIKE_UP' or geo_level == 'HIGH':
                penalty += 1
                shock_parts = []
                if oil_status == 'SPIKE_UP':
                    shock_parts.append('нефтяной шок (SPIKE_UP)')
                if geo_level == 'HIGH':
                    shock_parts.append('высокий геополитический стресс (HIGH)')
                reasons.append(f"Фундаментальный риск ({', '.join(shock_parts)}): снижение объёма для {action}.")
            elif macro_regime_val == 'RISK_OFF' and action == 'LONG':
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

        # 4. Wave 2 & 3 extra layers: Divergence & Strategy Fit (capped at +1 total penalty)
        divergence = _evaluate_divergence_db(base)
        strategy_fit = _evaluate_strategy_fit_db(resolved_account_id, strategy_name, macro_regime_val)
        extra_penalty = 0

        if divergence:
            pcode = divergence.get('pattern_code')
            if pcode == 'BULLISH_HYPE_CROWDED_TOP' and action == 'LONG':
                extra_penalty = 1
                reasons.append("Дивергенция BULLISH_HYPE_CROWDED_TOP: перегретый лонг против макро/контр-источников.")
            elif pcode == 'PANIC_CAPITULATION_DIVERGENCE' and action == 'SHORT':
                extra_penalty = 1
                reasons.append("Дивергенция PANIC_CAPITULATION_DIVERGENCE: паника и перепроданный фандинг (риск шорт-сквиза).")
            elif pcode == 'MACRO_HEADWIND_ALT_HYPE' and action == 'LONG':
                extra_penalty = 1
                reasons.append("Дивергенция MACRO_HEADWIND_ALT_HYPE: ажиотаж в альте против RISK_OFF макро.")

        if strategy_fit and strategy_fit.get('sample_size', 0) >= 10:
            avg_r = strategy_fit.get('avg_r')
            win_rate = strategy_fit.get('win_rate_pct')
            if (avg_r is not None and avg_r < -0.15) or (win_rate is not None and win_rate < 35.0):
                extra_penalty = 1
                reasons.append(
                    f"Слабый исторический отклик стратегии {strategy_name} в режиме {strategy_fit['macro_regime']} "
                    f"(n={strategy_fit['sample_size']}, WR={win_rate}%, avgR={avg_r})."
                )

        penalty += min(1, extra_penalty)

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
            'asset_narrative': asset_narrative,
            'divergence': divergence,
            'strategy_fit': strategy_fit,
            'rag_hits': [
                {'title': h.get('title', ''), 'source': h.get('source', ''), 'date': h.get('date', '')}
                for h in rag_hits[:rag_limit]
            ],
        }
