import logging
from dataclasses import dataclass, field
from decimal import Decimal

from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.market_data.models import Candle
from apps.market_data.quality import DataQualityChecker, closed_candle_cutoff
from apps.risk.services import RiskManager
from apps.strategies.gate import ResearchGate
from apps.strategies.models import OrchestratorDecision, PathConfig

logger = logging.getLogger(__name__)


PATH_MARKET_MAKING = 'MARKET_MAKING'
PATH_CARRY = 'CARRY'
PATH_DIRECTIONAL = 'DIRECTIONAL'

STATUS_READY = 'READY'
STATUS_WAIT = 'WAIT'
STATUS_ANALYTICS_ONLY = 'ANALYTICS_ONLY'
STATUS_BLOCKED = 'BLOCKED'
STATUS_BLOCKED_LIVE = 'BLOCKED_LIVE'
STATUS_DISABLED = 'DISABLED'
STATUS_UNAVAILABLE = 'UNAVAILABLE'

PATH_LABELS = {
    PATH_MARKET_MAKING: 'Inventory / Market-Making',
    PATH_CARRY: 'Conditional Carry',
    PATH_DIRECTIONAL: 'Directional / Swing',
}


@dataclass
class PathEvaluation:
    path: str
    label: str
    status: str
    reason: str
    allocation_pct: float = 0.0
    max_allocation_pct: float = 0.0
    metrics: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            'path': self.path,
            'label': self.label,
            'status': self.status,
            'reason': self.reason,
            'allocation_pct': round(float(self.allocation_pct), 2),
            'max_allocation_pct': round(float(self.max_allocation_pct), 2),
            'metrics': self.metrics,
        }


def _ema(values: list[float], period: int) -> list[float | None]:
    if period <= 0 or len(values) < period:
        return [None] * len(values)
    k = 2.0 / (period + 1.0)
    result: list[float | None] = [None] * (period - 1)
    prev = sum(values[:period]) / period
    result.append(prev)
    for value in values[period:]:
        prev = value * k + prev * (1.0 - k)
        result.append(prev)
    return result


class Orchestrator:
    """YOLO / Hybrid capital allocator.

    This layer is deliberately conservative. It can say "cash" and it cannot
    bypass ResearchGate, RiskGuard, data-quality checks or LIVE confirmation.
    It only allocates to paths whose executor is marked ready in PathConfig.
    """

    @classmethod
    def evaluate(
        cls,
        account=None,
        pair=None,
        mode: str | None = None,
        trade_mode: str = 'PAPER',
        persist: bool = True,
    ) -> dict:
        settings = SystemGlobalSettings.get_settings()
        mode = (mode or settings.execution_mode or 'EXPERT').upper()
        if mode not in ('EXPERT', 'HYBRID', 'YOLO'):
            mode = 'EXPERT'
        trade_mode = (trade_mode or 'PAPER').upper()
        if trade_mode not in ('PAPER', 'LIVE'):
            trade_mode = 'PAPER'

        configs = {c.path: c for c in PathConfig.ensure_defaults()}
        evaluations = [
            cls._evaluate_market_making(
                configs[PATH_MARKET_MAKING], settings, pair=pair, trade_mode=trade_mode,
            ),
            cls._evaluate_carry(
                configs[PATH_CARRY], settings, pair=pair, trade_mode=trade_mode,
                account=account,
            ),
            cls._evaluate_directional(
                configs[PATH_DIRECTIONAL], settings, pair=pair, trade_mode=trade_mode,
            ),
        ]

        reasons = []
        if mode == 'EXPERT':
            for evaluation in evaluations:
                evaluation.allocation_pct = 0.0
            cash_pct = 100.0
            reasons.append('Expert mode: allocations are manual, the orchestrator is advisory only.')
        else:
            cash_pct = cls._allocate(evaluations, settings)
            for evaluation in evaluations:
                if evaluation.allocation_pct > 0:
                    reasons.append(
                        f"{evaluation.label}: allocate {evaluation.allocation_pct:.2f}% "
                        f"({evaluation.reason})"
                    )
                else:
                    reasons.append(f"{evaluation.label}: 0% ({evaluation.reason})")
            reasons.append(f"Cash buffer: {cash_pct:.2f}%.")

        regime = cls.detect_regime(pair) if pair else 'UNKNOWN'
        risk_snapshot = cls._risk_snapshot(account)

        decision = {
            'account_id': getattr(account, 'id', None),
            'pair': getattr(pair, 'symbol', None),
            'mode': mode,
            'trade_mode': trade_mode,
            'regime': regime,
            'cash_pct': round(cash_pct, 2),
            'allocated_pct': round(100.0 - cash_pct, 2),
            'paths': [e.as_dict() for e in evaluations],
            'reasons': reasons,
            'risk_snapshot': risk_snapshot,
            'execution_allowed': mode == 'YOLO' and trade_mode == 'PAPER',
            'created_at': timezone.now().isoformat(),
        }

        if persist and account is not None:
            record = OrchestratorDecision.objects.create(
                account=account,
                pair=pair,
                mode=mode,
                trade_mode=trade_mode,
                regime=regime,
                cash_pct=Decimal(str(decision['cash_pct'])),
                allocations=decision['paths'],
                reasons=reasons,
                risk_snapshot=risk_snapshot,
            )
            decision['id'] = record.id

        return decision

    @classmethod
    def _allocate(cls, evaluations: list[PathEvaluation], settings) -> float:
        max_gross = min(
            float(settings.yolo_max_gross_pct),
            max(0.0, 100.0 - float(settings.yolo_cash_buffer_pct)),
        )
        ready = [e for e in evaluations if e.status == STATUS_READY and e.max_allocation_pct > 0]
        if not ready or max_gross <= 0:
            for evaluation in evaluations:
                evaluation.allocation_pct = 0.0
            return 100.0

        per_path = min(float(settings.yolo_max_path_pct), max_gross / len(ready))
        for evaluation in ready:
            evaluation.allocation_pct = round(
                max(0.0, min(per_path, float(evaluation.max_allocation_pct))), 2,
            )

        allocated = sum(e.allocation_pct for e in evaluations)
        # Never allow rounding or a bad config to exceed the gross cap.
        if allocated > max_gross:
            scale = max_gross / allocated
            for evaluation in evaluations:
                evaluation.allocation_pct = round(evaluation.allocation_pct * scale, 2)
            allocated = sum(e.allocation_pct for e in evaluations)
        return round(max(0.0, 100.0 - allocated), 2)

    @classmethod
    def _evaluate_market_making(
        cls, config: PathConfig, settings, pair=None, trade_mode='PAPER',
    ) -> PathEvaluation:
        max_pct = float(config.max_allocation_pct)
        if not config.is_enabled or not settings.market_making_enabled:
            return PathEvaluation(
                PATH_MARKET_MAKING, PATH_LABELS[PATH_MARKET_MAKING],
                STATUS_DISABLED,
                'Disabled until L2 order book, toxicity filters and inventory engine are implemented.',
                max_allocation_pct=max_pct,
            )
        if not config.execution_ready:
            return PathEvaluation(
                PATH_MARKET_MAKING, PATH_LABELS[PATH_MARKET_MAKING],
                STATUS_UNAVAILABLE,
                'L2/websocket feed and cancel/replace executor are not implemented.',
                max_allocation_pct=max_pct,
            )
        if trade_mode == 'LIVE' and not config.live_ready:
            return PathEvaluation(
                PATH_MARKET_MAKING, PATH_LABELS[PATH_MARKET_MAKING],
                STATUS_BLOCKED_LIVE,
                'LIVE market-making executor is not tested.',
                max_allocation_pct=max_pct,
            )
        return PathEvaluation(
            PATH_MARKET_MAKING, PATH_LABELS[PATH_MARKET_MAKING],
            STATUS_READY, 'Executor is marked ready.', max_allocation_pct=max_pct,
        )

    @classmethod
    def _evaluate_carry(
        cls, config: PathConfig, settings, pair=None, trade_mode='PAPER',
        account=None,
    ) -> PathEvaluation:
        max_pct = float(config.max_allocation_pct)
        if not config.is_enabled:
            return PathEvaluation(
                PATH_CARRY, PATH_LABELS[PATH_CARRY], STATUS_DISABLED,
                'Path disabled in PathConfig.', max_allocation_pct=max_pct,
            )
        if pair is None:
            return PathEvaluation(
                PATH_CARRY, PATH_LABELS[PATH_CARRY], STATUS_UNAVAILABLE,
                'No pair selected for carry analysis.', max_allocation_pct=max_pct,
            )
        try:
            # Use the executor's analysis, not the raw APR analyzer: it also
            # checks current funding, basis and quote freshness. Import here to
            # avoid an orchestrator <-> carry_execution import cycle.
            from apps.strategies.carry_execution import CarryEngine
            result = CarryEngine.analyze_pair(
                account, pair,
                capital_pct=Decimal(str(max_pct)),
                now=timezone.now(),
            )
        except Exception as e:
            logger.warning('Carry evaluation failed for %s: %s', pair.symbol, e)
            return PathEvaluation(
                PATH_CARRY, PATH_LABELS[PATH_CARRY], STATUS_UNAVAILABLE,
                f'Carry analysis error: {e}', max_allocation_pct=max_pct,
            )

        metrics = {
            'net_apr_pct': result.get('net_apr_pct'),
            'gross_apr_pct': result.get('gross_apr_pct'),
            'funding_30d_apr_pct': result.get('funding_30d_apr_pct'),
            'sample_days': result.get('sample_days'),
            'negative_funding_share_pct': result.get('negative_funding_share_pct'),
            'basis_pct': result.get('basis_pct'),
            'price_age_minutes': result.get('price_age_minutes'),
            'is_actionable': result.get('is_actionable', False),
        }
        if result.get('error'):
            return PathEvaluation(
                PATH_CARRY, PATH_LABELS[PATH_CARRY], STATUS_UNAVAILABLE,
                result['error'], max_allocation_pct=max_pct, metrics=metrics,
            )
        if not result.get('is_actionable'):
            return PathEvaluation(
                PATH_CARRY, PATH_LABELS[PATH_CARRY], STATUS_WAIT,
                result.get('carry_reason')
                or result.get('note')
                or 'Carry is not above the configured threshold.',
                max_allocation_pct=max_pct, metrics=metrics,
            )
        if not config.execution_ready or not settings.carry_execution_enabled:
            return PathEvaluation(
                PATH_CARRY, PATH_LABELS[PATH_CARRY], STATUS_ANALYTICS_ONLY,
                'Carry is attractive, but the paired-leg spot+perp executor is not enabled.',
                max_allocation_pct=max_pct, metrics=metrics,
            )
        if trade_mode == 'LIVE' and not config.live_ready:
            return PathEvaluation(
                PATH_CARRY, PATH_LABELS[PATH_CARRY], STATUS_BLOCKED_LIVE,
                'LIVE carry blocked: the live spot+perp paired-leg executor is not tested.',
                max_allocation_pct=max_pct, metrics=metrics,
            )
        return PathEvaluation(
            PATH_CARRY, PATH_LABELS[PATH_CARRY], STATUS_READY,
            'Carry above threshold and paired-leg executor is ready.',
            max_allocation_pct=max_pct, metrics=metrics,
        )

    @classmethod
    def _evaluate_directional(cls, config: PathConfig, settings, pair=None, trade_mode='PAPER') -> PathEvaluation:
        max_pct = float(config.max_allocation_pct)
        if not config.is_enabled:
            return PathEvaluation(
                PATH_DIRECTIONAL, PATH_LABELS[PATH_DIRECTIONAL], STATUS_DISABLED,
                'Path disabled in PathConfig.', max_allocation_pct=max_pct,
            )
        if pair is None:
            return PathEvaluation(
                PATH_DIRECTIONAL, PATH_LABELS[PATH_DIRECTIONAL], STATUS_UNAVAILABLE,
                'No pair selected.', max_allocation_pct=max_pct,
            )
        if getattr(settings, 'strategy_mode', None) == 'CARRY_ONLY':
            return PathEvaluation(
                PATH_DIRECTIONAL, PATH_LABELS[PATH_DIRECTIONAL], STATUS_DISABLED,
                'Strategy mode CARRY_ONLY: directional entries are disabled.',
                max_allocation_pct=max_pct,
            )
        if trade_mode == 'LIVE' and not config.live_ready:
            return PathEvaluation(
                PATH_DIRECTIONAL, PATH_LABELS[PATH_DIRECTIONAL], STATUS_BLOCKED_LIVE,
                'LIVE directional executor is not marked live-ready.',
                max_allocation_pct=max_pct,
            )

        quality = DataQualityChecker.check_pair(pair, '1h', lookback=260)
        metrics = {
            'quality_ok': quality['ok'],
            'quality_score': quality['score'],
            'bars': quality['metrics'].get('bars'),
            'last_closed': quality['metrics'].get('last_closed'),
        }
        if not quality['ok']:
            errors = [i['message'] for i in quality['issues'] if i['severity'] == 'ERROR']
            return PathEvaluation(
                PATH_DIRECTIONAL, PATH_LABELS[PATH_DIRECTIONAL], STATUS_BLOCKED,
                'Data quality failed: ' + '; '.join(errors),
                max_allocation_pct=max_pct, metrics=metrics,
            )

        gate = ResearchGate.evaluate(
            pair, settings,
            strategy=ResearchGate.strategy_for_mode(getattr(settings, 'strategy_mode', None)),
        )
        metrics['research_allowed'] = gate.allowed
        metrics['research_reason'] = gate.reason
        if trade_mode == 'LIVE' and not gate.allowed:
            return PathEvaluation(
                PATH_DIRECTIONAL, PATH_LABELS[PATH_DIRECTIONAL], STATUS_BLOCKED_LIVE,
                f'LIVE blocked by ResearchGate: {gate.reason}',
                max_allocation_pct=max_pct, metrics=metrics,
            )

        if not config.execution_ready:
            return PathEvaluation(
                PATH_DIRECTIONAL, PATH_LABELS[PATH_DIRECTIONAL], STATUS_UNAVAILABLE,
                'Directional executor is not marked ready.',
                max_allocation_pct=max_pct, metrics=metrics,
            )

        reason = 'Data quality OK'
        if trade_mode == 'PAPER':
            reason += '; PAPER does not require a live research approval'
        else:
            reason += '; ResearchGate approved'
        return PathEvaluation(
            PATH_DIRECTIONAL, PATH_LABELS[PATH_DIRECTIONAL], STATUS_READY,
            reason, max_allocation_pct=max_pct, metrics=metrics,
        )

    @classmethod
    def _risk_snapshot(cls, account) -> dict:
        if account is None:
            return {}
        policy = RiskManager.get_active_policy()
        from apps.execution.models import Position
        return {
            'balance_usdt': float(account.balance_usdt or 0),
            'open_positions': Position.objects.filter(account=account, status='OPEN').count(),
            'max_open_positions': policy.max_open_positions,
            'max_risk_per_trade_pct': float(policy.max_risk_per_trade_pct),
            'max_daily_drawdown_pct': float(policy.max_daily_drawdown_pct),
            'max_total_drawdown_pct': float(policy.max_total_drawdown_pct),
            'max_leverage': policy.max_leverage,
        }

    @classmethod
    def detect_regime(cls, pair) -> str:
        bars = list(
            Candle.objects.filter(
                pair=pair, timeframe='1h',
                timestamp__lte=closed_candle_cutoff('1h'),
            ).order_by('-timestamp')[:240]
        )
        bars.reverse()
        if len(bars) < 200:
            return 'UNKNOWN'
        closes = [float(b.close) for b in bars]
        ema50 = _ema(closes, 50)
        ema200 = _ema(closes, 200)
        if ema50[-1] is None or ema200[-1] is None:
            return 'UNKNOWN'
        fast = float(ema50[-1])
        slow = float(ema200[-1])
        reference = ema50[-20] if ema50[-20] is not None else ema50[-1]
        slope = fast - float(reference)
        if fast > slow * 1.001 and slope > 0:
            return 'TREND_UP'
        if fast < slow * 0.999 and slope < 0:
            return 'TREND_DOWN'
        return 'CHOP'
