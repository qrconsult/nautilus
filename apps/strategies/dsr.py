"""Единая точка расчёта и чтения Deflated Sharpe Ratio (Bailey, López de Prado).

Модуль не зависит от Django-моделей и базы данных, поэтому его безопасно
импортировать из ``backtest``, ``gate``, ``math_audit`` и команд управления.
"""

from __future__ import annotations

import math
import statistics
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN

# Размер семейства гипотез кампании 01.12.2026: 25 пар × 8 стратегий × 4 ТФ
# за вычетом пар без истории (вариант B: поправка на множественность).
TRIALS_MULTIPLICITY = 776

DSR_QUANT = Decimal('0.0001')
_STD_EPS = 1e-12


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_cdf_inv(p: float) -> float:
    """Approximation of the normal inverse CDF (Acklam), enough for DSR."""
    if p <= 0:
        return -8.0
    if p >= 1:
        return 8.0
    a = [
        -3.969683028665376e+01, 2.209460984245205e+02, -2.759285104469687e+02,
        1.383577518672690e+02, -3.066479806614716e+01, 2.506628277459239e+00,
    ]
    b = [
        -5.447609879822406e+01, 1.615858368580409e+02, -1.556989798598866e+02,
        6.680131188771972e+01, -1.328068155288572e+01,
    ]
    c = [
        -7.784894002430293e-03, -3.223964580411365e-01, -2.400758277161838e+00,
        -2.549732539343734e+00, 4.374664141464968e+00, 2.938163982698783e+00,
    ]
    d = [
        7.784695709041462e-03, 3.224671290700398e-01, 2.445134137142996e+00,
        3.754408661907416e+00,
    ]
    plow = 0.02425
    if p < plow:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
               ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
    if p > 1.0 - plow:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
                ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
    q = p - 0.5
    r = q * q
    return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / \
           (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)


def _validate_trials(trials: int, min_trials: int = 1) -> int:
    if isinstance(trials, bool) or not isinstance(trials, int) or trials < min_trials:
        raise ValueError(f"trials должен быть целым >= {min_trials}, получено: {trials!r}")
    return trials


def _deflated_sharpe(returns: list[float], trials: int) -> float:
    """Deflated Sharpe Ratio по Bailey и López de Prado.

    При trials > 1 и нулевой дисперсии доходностей возвращает 0.0 (fail-closed):
    вырожденный ряд без разброса не должен обходить штраф за множественность.
    """
    trials = _validate_trials(trials, min_trials=1)
    if len(returns) < 20:
        return 0.0

    mean_r = statistics.fmean(returns)
    std_r = statistics.pstdev(returns)

    if std_r <= _STD_EPS:
        if trials > 1:
            return 0.0
        return 1.0 if mean_r > 0 else 0.0

    skew = statistics.fmean([((r - mean_r) / std_r) ** 3 for r in returns])
    kurt = statistics.fmean([((r - mean_r) / std_r) ** 4 for r in returns])
    sr = mean_r / std_r
    denom = 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr
    if denom <= 0.0:
        return 0.0

    n = len(returns)
    if trials > 1:
        gamma = 0.5772156649
        sr0 = math.sqrt(1.0 / max(1, n - 1)) * (
            (1.0 - gamma) * _norm_cdf_inv(1.0 - 1.0 / trials)
            + gamma * _norm_cdf_inv(1.0 - 1.0 / (trials * math.e))
        )
    else:
        sr0 = 0.0
    deflated = _norm_cdf((sr - sr0) * math.sqrt(max(1, n - 1)) / math.sqrt(denom))
    return deflated if math.isfinite(deflated) else 0.0


def deflated_sharpe_multiplicity(
    returns: list[float],
    trials: int = TRIALS_MULTIPLICITY,
) -> float:
    """DSR с поправкой на множественные сравнения (N > 1 обязателен)."""
    _validate_trials(trials, min_trials=2)
    return _deflated_sharpe(returns, trials)


def quantize_dsr(value) -> Decimal | None:
    """Единое округление DSR до 4 знаков после запятой; None при отсутствии."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, (int, float, str)):
        try:
            dec = Decimal(str(value))
        except (InvalidOperation, ValueError):
            return None
    else:
        return None
    if not dec.is_finite():
        return None
    return dec.quantize(DSR_QUANT, rounding=ROUND_HALF_EVEN)


def effective_dsr(
    result,
    expected_trials: int = TRIALS_MULTIPLICITY,
) -> Decimal | None:
    """Единственный источник DSR для гейта, фильтров и UI.

    Возвращает Decimal (4 знака) только если сохранён multiplicity-DSR и его
    число испытаний совпадает с текущим ``expected_trials``. Иначе None (fail-closed).
    """
    if result is None:
        return None
    trials = getattr(result, 'deflated_sharpe_trials', None)
    if isinstance(trials, bool) or trials != expected_trials:
        return None
    raw = getattr(result, 'deflated_sharpe_multiplicity', None)
    return quantize_dsr(raw)
