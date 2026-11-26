"""Trade Decision Card: single actionable trade plan for Terminal & Advisor."""

from __future__ import annotations


def _to_float(val) -> float | None:
    if val is None or val == '':
        return None
    try:
        num = float(val)
        return num if num > 0 else None
    except (TypeError, ValueError):
        return None


def build_trade_decision_card(
    pair,
    account,
    policy,
    strategy_result: dict | None,
    arbiter: dict | None,
    snapshot: dict | None,
) -> dict:
    """Build a human-readable, complete trading decision card with position sizing & checks."""
    sig = strategy_result or {}
    snap = snapshot or {}
    arb = arbiter or {}

    raw_action = str(sig.get('action') or 'HOLD').upper()
    arb_verdict = str(arb.get('verdict') or '').upper()
    strategy_label = str(sig.get('strategy_label') or sig.get('strategy') or 'Активная стратегия')
    reason = str(sig.get('reason') or '').strip()

    balance = float(getattr(account, 'balance_usdt', 0) or 0)
    risk_pct = float(getattr(policy, 'max_risk_per_trade_pct', 1.0) or 1.0)
    risk_usd = round(balance * (risk_pct / 100.0), 2) if balance > 0 else 0.0

    mark_price = _to_float(snap.get('mark_price'))
    entry = _to_float(sig.get('entry_price')) or mark_price
    stop_loss = _to_float(sig.get('stop_loss') or sig.get('stop_loss_price'))

    # Determine final verdict
    verdict = raw_action if raw_action in ('LONG', 'SHORT') else 'WAIT'
    if verdict in ('LONG', 'SHORT') and arb_verdict == 'VETO':
        verdict = 'WAIT'
        verdict_label = f"Вето ИИ-Арбитра ({raw_action} заблокирован)"
        arb_reasons = '; '.join(arb.get('reasons') or [])
        summary = arb_reasons or 'ИИ-Арбитр заблокировал вход из-за встречного фона источников.'
    elif verdict == 'LONG':
        verdict_label = 'Готовый вход LONG'
        summary = reason or 'Сигнал LONG подтверждён активной стратегией.'
    elif verdict == 'SHORT':
        verdict_label = 'Готовый вход SHORT'
        summary = reason or 'Сигнал SHORT подтверждён активной стратегией.'
    else:
        verdict_label = 'Ожидание сетапа'
        summary = reason or 'Явного сигнала на вход нет — ждём закрытия свечи или подтверждения тренда.'

    # Preview fallback stop if WAIT & entry exists (2% reference stop for quick sizing preview)
    preview = verdict == 'WAIT'
    if preview and entry and not stop_loss:
        stop_loss = round(entry * 0.98, 6)

    stop_pct = None
    size_usd = None
    qty = None
    tp1 = tp2 = tp3 = None
    rr_tp2 = 2.0

    if entry and stop_loss and entry != stop_loss:
        risk_dist = abs(entry - stop_loss)
        stop_pct = round((risk_dist / entry) * 100.0, 2)
        direction = -1.0 if (verdict == 'SHORT' or (preview and stop_loss > entry)) else 1.0
        tp1 = round(entry + direction * risk_dist * 1.0, 6)
        tp2 = round(entry + direction * risk_dist * 2.0, 6)
        tp3 = round(entry + direction * risk_dist * 3.0, 6)
        if risk_usd > 0 and stop_pct > 0:
            raw_size = risk_usd / (stop_pct / 100.0)
            if arb_verdict == 'REDUCE_50' and not preview:
                raw_size *= 0.5
            size_usd = round(raw_size, 2)
            qty = round(size_usd / entry, 6)

    # 3 human-readable checks
    trend_status = 'ok' if raw_action in ('LONG', 'SHORT') else 'warn'
    data_ok = bool(snap.get('has_candles', False)) or bool(mark_price)
    data_status = 'ok' if data_ok else 'block'
    if arb_verdict == 'VETO':
        arb_status = 'block'
        arb_detail = arb.get('label') or 'Вето по контексту'
    elif arb_verdict == 'REDUCE_50':
        arb_status = 'warn'
        arb_detail = 'Снижение объёма на 50%'
    elif arb_verdict == 'APPROVE':
        arb_status = 'ok'
        arb_detail = 'Контекст подтверждает'
    else:
        arb_status = 'warn'
        arb_detail = arb.get('label') or 'Нейтральный фон'

    checks = [
        {
            'label': 'Стратегия',
            'status': trend_status,
            'detail': f"{strategy_label}: {raw_action}",
        },
        {
            'label': 'Данные рынка',
            'status': data_status,
            'detail': 'Котировки и свечи актуальны' if data_ok else 'Нет свечей — нажмите «Обновить»',
        },
        {
            'label': 'ИИ-Арбитр',
            'status': arb_status,
            'detail': arb_detail,
        },
    ]

    return {
        'symbol': getattr(pair, 'symbol', '') if pair else '',
        'verdict': verdict,
        'verdict_label': verdict_label,
        'summary': summary,
        'strategy_label': strategy_label,
        'plan': {
            'entry': round(entry, 6) if entry else None,
            'stop_loss': round(stop_loss, 6) if stop_loss else None,
            'stop_pct': stop_pct,
            'tp1': tp1,
            'tp2': tp2,
            'tp3': tp3,
            'rr_tp2': rr_tp2 if tp2 else None,
            'size_usd': size_usd,
            'qty': qty,
            'risk_usd': risk_usd,
            'preview': preview,
        },
        'checks': checks,
        'market_snapshot': {
            'mark_price': mark_price,
            'change_24h_pct': snap.get('change_24h_pct'),
            'volume_24h_usd': snap.get('volume_24h_usd'),
            'open_interest_usd': snap.get('open_interest_usd'),
            'funding_pct': snap.get('funding_pct'),
        },
    }
