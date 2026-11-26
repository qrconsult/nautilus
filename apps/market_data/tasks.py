import logging
import os
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from apps.core.models import SystemHeartbeat
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.accounts.models import UserTradingProfile, SystemGlobalSettings
from apps.market_data.services import CryptoCollector
from apps.strategies.services import (
    FundingOISqueezeStrategy,
    ModerateTrendStrategy,
    TripleSuperTrendStrategy,
)
from apps.strategies.carry_execution import CarryEngine


def scheduler_source() -> str:
    """Источник цикла: 'docker' для контейнера, 'in_app' для кнопок/потоков."""
    return os.getenv('NAUTILUS_SCHEDULER_SOURCE', 'in_app').strip() or 'in_app'
from apps.strategies.gate import ResearchGate
from apps.strategies.models import CarryPosition
from apps.strategies.orchestrator import Orchestrator
from apps.decision.arbiter import SignalArbiter
from apps.decision.influencer_context import InfluencerContextService
from apps.decision.services import LLMSanityChecker
from apps.decision.telegram import TelegramNotifier
from apps.risk.services import RiskManager
from apps.execution.models import Position, TradeProposal
from apps.execution.services import ExecutionEngine

logger = logging.getLogger(__name__)


def _create_manual_signal_proposal(account, pair, signal: dict, influencer_ctx: dict | None = None):
    """Создаёт карточку ручного сигнала (без API-ключей) с риск-сайзингом и дедупликацией."""
    now = timezone.now()
    TradeProposal.objects.filter(
        account=account, status='PENDING', expires_at__lte=now,
    ).update(status='EXPIRED', decided_at=now)

    if TradeProposal.objects.filter(
        account=account, pair=pair, status='PENDING', expires_at__gt=now,
    ).exists():
        return None, Decimal('0'), Decimal('0')

    entry = Decimal(str(signal['entry_price']))
    stop = Decimal(str(signal['stop_loss']))
    size_usd = ExecutionEngine.calculate_position_size(
        account, pair, entry, stop, policy=RiskManager.get_active_policy(),
    )
    arbiter = SignalArbiter.evaluate(signal, influencer_ctx=influencer_ctx)
    if arbiter.get('verdict') == 'REDUCE_50' and size_usd > 0:
        reduced = (size_usd * Decimal('0.5')).quantize(Decimal('0.01'))
        min_notional = Decimal(str(pair.min_notional or 0))
        if reduced >= min_notional:
            size_usd = reduced
    qty = (size_usd / entry).quantize(Decimal('0.000001')) if entry > 0 and size_usd > 0 else Decimal('0')

    ttl_hours = 4 if signal.get('timeframe') == '4h' else 1
    proposal = TradeProposal.objects.create(
        account=account,
        pair=pair,
        mode='MANUAL',
        side=signal['action'],
        size_usd=size_usd if size_usd > 0 else Decimal('0'),
        entry_price=entry,
        stop_loss_price=stop,
        take_profit_price=Decimal(str(signal['take_profit'])) if signal.get('take_profit') else None,
        reason=str(signal.get('reason', '')),
        signal={
            'strategy': str(signal.get('strategy', '')),
            'timeframe': str(signal.get('timeframe', '4h')),
            'step_r': signal.get('step_r'),
            'stop_pct': signal.get('stop_pct'),
            'trailing_ladder': signal.get('trailing_ladder') or [],
            'metrics': signal.get('metrics') or {},
            'influencer_summary': (influencer_ctx or {}).get('summary_line', ''),
            'influencer_bias': (influencer_ctx or {}).get('bias', ''),
            'arbiter': arbiter,
            'qty': str(qty),
        },
        expires_at=now + timedelta(hours=ttl_hours),
    )
    return proposal, size_usd, qty


def run_market_data_scheduler():
    """
    Фоновый автопилотный цикл:
    1. Сбор свечей, Funding Rate и OI по всем монетам (строго в рамках своей биржи).
    2. Сопровождение открытых позиций: Trailing-Stop & Breakeven (включая MANUAL-алерты).
    3. Сигнальный режим (SIGNALS) или автопилот (EXPERT / HYBRID / YOLO).
    4. Оповещения в Telegram и heartbeat для watchdog.
    """
    started = timezone.now()
    accounts = ExchangeAccount.objects.filter(is_active=True)
    profiles = UserTradingProfile.objects.all()
    global_settings = SystemGlobalSettings.get_settings()
    strategy_mode = global_settings.strategy_mode
    execution_mode = global_settings.execution_mode
    influencer_ctx = InfluencerContextService.get_recent_context(limit=10)
    total_updated = 0
    signals_found = 0
    trades_opened = 0
    proposals_created = 0
    carry_opened = 0
    carry_marked = 0

    SystemHeartbeat.objects.update_or_create(
        name='market_data_scheduler',
        defaults={'last_seen': started, 'details': {
            'state': 'running', 'mode': strategy_mode, 'execution_mode': execution_mode,
            'source': scheduler_source(),
        }},
    )

    for acc in accounts:
        pairs = TradingPair.objects.filter(exchange=acc, is_active=True)
        if not pairs.exists():
            continue

        try:
            collector = CryptoCollector(acc.exchange_id, acc)
        except Exception as e:
            logger.error(f"Не удалось инициализировать сборщик для {acc}: {e}")
            continue

        current_prices = {}
        carry_prices = {}

        # 1. Сбор данных (публичный API — ключи не требуются)
        for pair in pairs:
            try:
                metric = collector.fetch_and_save_derivatives(pair.symbol, acc)
                # 300, а не 220: одна свеча формирующаяся и отбрасывается
                # quality-фильтром, EMA200 должна остаться прогретой.
                collector.fetch_and_save_candles(pair.symbol, '1h', 300, account=acc)
                if strategy_mode == 'TRIPLE_SUPERTREND' or execution_mode == 'SIGNALS':
                    collector.fetch_and_save_candles(pair.symbol, '4h', 260, account=acc)
                total_updated += 1

                if metric and metric.mark_price:
                    current_prices[pair.symbol] = metric.mark_price
                spot_price = getattr(metric, 'spot_price', None) if metric else None
                if metric and metric.mark_price and spot_price:
                    carry_prices[pair.symbol] = (
                        spot_price, metric.mark_price,
                        getattr(metric, 'funding_rate', None),
                    )

                allocation_pct = Decimal('100')
                if execution_mode in ('YOLO', 'HYBRID'):
                    decision = Orchestrator.evaluate(
                        acc, pair, mode=execution_mode, trade_mode='PAPER', persist=False,
                    )
                    directional = next(
                        (p for p in decision['paths'] if p['path'] == 'DIRECTIONAL'),
                        None,
                    )
                    if (
                        directional is None
                        or directional['status'] != 'READY'
                        or directional['allocation_pct'] <= 0
                    ):
                        logger.info(
                            f"{execution_mode}: {pair.symbol} -> cash; "
                            f"{directional.get('reason') if directional else 'no directional path'}"
                        )
                        continue
                    policy = RiskManager.get_active_policy()
                    max_positions = Decimal(str(max(1, int(policy.max_open_positions))))
                    portfolio_cap_pct = Decimal(str(min(
                        float(decision['allocated_pct']),
                        float(global_settings.yolo_max_gross_pct),
                    )))
                    allocation_pct = min(
                        Decimal(str(directional['allocation_pct'])),
                        portfolio_cap_pct / max_positions,
                    ).quantize(Decimal('0.01'))
                    logger.info(
                        f"{execution_mode}: {pair.symbol} -> DIRECTIONAL {allocation_pct}% "
                        f"(portfolio cap {portfolio_cap_pct}% / {max_positions} slots; "
                        f"cash {decision['cash_pct']}%, regime {decision['regime']})"
                    )

                if strategy_mode == 'CARRY_ONLY':
                    continue

                # 2. Анализ стратегии — строго по этой паре и этой бирже.
                if strategy_mode == 'TRIPLE_SUPERTREND':
                    strategy = TripleSuperTrendStrategy()
                elif strategy_mode == 'MODERATE_TREND':
                    strategy = ModerateTrendStrategy()
                else:
                    strategy = FundingOISqueezeStrategy.from_db(pair.symbol, account=acc)
                signal = strategy.analyze(pair.symbol, account=acc)

                if signal.get('action') not in ['LONG', 'SHORT']:
                    continue
                signals_found += 1

                # ДЕДУПЛИКАЦИЯ: не смешиваем directional и carry на одной паре.
                already_open = (
                    Position.objects.filter(account=acc, pair=pair, status='OPEN').exists()
                    or CarryPosition.objects.filter(
                        account=acc, pair=pair, status='OPEN',
                    ).exists()
                )
                if already_open:
                    logger.debug(f"Сигнал по {pair.symbol} пропущен: позиция уже открыта.")
                    continue

                if execution_mode == 'SIGNALS':
                    proposal, size_usd, qty = _create_manual_signal_proposal(
                        acc, pair, signal, influencer_ctx=influencer_ctx,
                    )
                    if proposal is not None:
                        proposals_created += 1
                        logger.warning(
                            f"📡 [SIGNALS] Карточка сигнала #{proposal.id}: {signal['action']} {pair.symbol} "
                            f"(объём ${size_usd}, стоп {signal['stop_loss']:.4f})"
                        )
                        TelegramNotifier.send_signal_alert(
                            signal,
                            size_usd=size_usd if size_usd > 0 else None,
                            qty=qty if qty > 0 else None,
                            influencer_ctx=influencer_ctx,
                        )
                    continue

                # Базовый вердикт LLM: для алерта и для LIVE-фильтра.
                base_verdict = LLMSanityChecker.evaluate_signal(signal)
                logger.warning(f"🔔 НАЙДЕН СЕТАП: {signal['action']} {pair.symbol}! Обоснование: {signal['reason']}")
                TelegramNotifier.send_signal_alert(signal, base_verdict, influencer_ctx=influencer_ctx)

                if execution_mode == 'EXPERT':
                    logger.info(
                        "EXPERT mode: signal recorded but not auto-executed. "
                        "Use the dashboard for a manual order."
                    )
                    continue

                # 3. АВТОПИЛОТ: исполняем для каждого профиля с включенным автопилотом.
                for prof in profiles:
                    if not prof.is_autopilot_enabled:
                        continue
                    # Изоляция: чужой профиль не торгует на аккаунте владельца
                    if acc.user_id is not None and prof.user_id != acc.user_id:
                        continue

                    trade_mode = prof.trading_mode
                    if trade_mode == 'LIVE' and not global_settings.allow_live_trading:
                        logger.warning(
                            f"ПРОФИЛЬ {prof.user.username}: LIVE запрещён глобальным тумблером — "
                            f"сделка исполнена в PAPER."
                        )
                        trade_mode = 'PAPER'

                    if trade_mode == 'LIVE':
                        gate = ResearchGate.evaluate(
                            pair, global_settings,
                            strategy=ResearchGate.strategy_for_mode(strategy_mode),
                        )
                        if not gate.allowed:
                            logger.warning(
                                f"ПРОФИЛЬ {prof.user.username}: LIVE заблокирован ResearchGate "
                                f"({gate.reason}) — сделка исполнена в PAPER."
                            )
                            trade_mode = 'PAPER'

                    # Персональные настройки ИИ: свой ключ/промпт/модель, если заданы
                    if prof.override_global_ai:
                        profile_verdict = LLMSanityChecker.evaluate_signal(signal, user_profile=prof)
                    else:
                        profile_verdict = base_verdict

                    if not profile_verdict.is_approved:
                        # PAPER — исследовательский режим: если LLM недоступен,
                        # не блокируем сбор статистики. LIVE по-прежнему fail-closed.
                        if trade_mode == 'PAPER' and not getattr(profile_verdict, 'available', True):
                            logger.warning(
                                f"LLM недоступен: PAPER-вход {signal['action']} {pair.symbol} "
                                f"разрешён только для исследования (LIVE заблокирован)."
                            )
                        else:
                            logger.info(f"🛑 Автопилот: LLM-фильтр отклонил {signal['action']} {pair.symbol}")
                            continue

                    size_usd = ExecutionEngine.calculate_position_size(
                        acc, pair,
                        Decimal(str(signal['entry_price'])),
                        Decimal(str(signal['stop_loss'])),
                        policy=RiskManager.get_active_policy(),
                        capital_pct=allocation_pct,
                    )
                    if size_usd <= 0:
                        logger.warning(
                            f"Автопилот: риск-сайзинг дал 0 для {pair.symbol} "
                            f"(баланс ${acc.balance_usdt}, стоп {signal['stop_loss']}). Пропуск."
                        )
                        continue

                    if execution_mode == 'HYBRID':
                        now = timezone.now()
                        TradeProposal.objects.filter(
                            account=acc, status='PENDING', expires_at__lte=now,
                        ).update(status='EXPIRED', decided_at=now)
                        if TradeProposal.objects.filter(
                            account=acc, pair=pair, status='PENDING',
                            expires_at__gt=now,
                        ).exists():
                            logger.info(
                                f"HYBRID: {pair.symbol} already has a pending proposal."
                            )
                            continue
                        TradeProposal.objects.create(
                            account=acc,
                            pair=pair,
                            mode=trade_mode,
                            side=signal['action'],
                            size_usd=size_usd,
                            entry_price=Decimal(str(signal['entry_price'])),
                            stop_loss_price=Decimal(str(signal['stop_loss'])),
                            take_profit_price=(
                                Decimal(str(signal['take_profit']))
                                if signal.get('take_profit') else None
                            ),
                            reason=str(signal.get('reason', '')),
                            signal={
                                'strategy': str(signal.get('strategy', '')),
                                'reason': str(signal.get('reason', '')),
                                'score': str(signal.get('score', '')),
                            },
                            expires_at=timezone.now() + timedelta(minutes=30),
                        )
                        proposals_created += 1
                        logger.info(
                            f"HYBRID: proposal created for {signal['action']} "
                            f"{pair.symbol} ${size_usd} [{trade_mode}], awaiting confirmation."
                        )
                        continue

                    try:
                        ExecutionEngine.open_position(
                            account=acc,
                            pair=pair,
                            side=signal['action'],
                            size_usd=size_usd,
                            entry_price=Decimal(str(signal['entry_price'])),
                            stop_loss_price=Decimal(str(signal['stop_loss'])),
                            take_profit_price=Decimal(str(signal['take_profit'])) if signal.get('take_profit') else None,
                            mode=trade_mode
                        )
                        trades_opened += 1
                        logger.info(
                            f"🤖 АВТОПИЛОТ исполнил вход {signal['action']} {pair.symbol} "
                            f"на ${size_usd} в режиме [{trade_mode}]"
                        )
                    except Exception as ae:
                        logger.error(f"Отказ автопилота для {pair.symbol}: {ae}")

            except Exception as pe:
                logger.error(f"Ошибка сбора для {pair.symbol}: {pe}")

        # 3b. CARRY: mark/accrue/close existing positions. Auto-open only in
        # YOLO mode; EXPERT is manual and HYBRID must propose, not execute.
        if carry_prices:
            allow_carry_open = (
                execution_mode == 'YOLO'
                and global_settings.carry_execution_enabled
            )
            owner_profile = (
                UserTradingProfile.objects.filter(user=acc.user).first()
                if acc.user_id else None
            )
            from apps.strategies.models import PathConfig
            carry_live_allowed = (
                global_settings.allow_live_trading
                and bool(acc.api_key)
                and (owner_profile is not None and owner_profile.trading_mode == 'LIVE')
                and PathConfig.objects.filter(path='CARRY', live_ready=True).exists()
            )
            carry_trade_mode = 'LIVE' if carry_live_allowed else 'PAPER'

            carry_capital_pct = Decimal('0')
            if allow_carry_open:
                for candidate in pairs:
                    if candidate.symbol not in carry_prices:
                        continue
                    analysis = CarryEngine.analyze_pair(
                        acc, candidate,
                        capital_pct=Decimal(str(global_settings.yolo_max_path_pct)),
                        now=timezone.now(),
                    )
                    if analysis.get('is_actionable'):
                        decision = Orchestrator.evaluate(
                            acc, candidate, mode='YOLO',
                            trade_mode=carry_trade_mode, persist=False,
                        )
                        carry_eval = next(
                            (p for p in decision['paths'] if p['path'] == 'CARRY'),
                            None,
                        )
                        if (
                            carry_eval
                            and carry_eval['status'] == 'READY'
                            and carry_eval['allocation_pct'] > 0
                        ):
                            carry_capital_pct = Decimal(str(carry_eval['allocation_pct']))
                        break
            carry_result = CarryEngine.manage_account(
                acc,
                prices=carry_prices,
                allow_open=allow_carry_open and carry_capital_pct > 0,
                capital_pct=carry_capital_pct,
                now=timezone.now(),
                mode=carry_trade_mode,
            )
            carry_opened += carry_result.get('opened', 0)
            carry_marked += carry_result.get('updated', 0)
            for update in carry_result.get('updates', []):
                logger.info(f"🧲 [Carry]: {update}")
            for error in carry_result.get('errors', []):
                logger.error(f"🧲 [Carry] {acc.name}: {error}")

        # 4. ТРЕЙЛИНГ-СТОП И СОПРОВОЖДЕНИЕ СДЕЛОК
        if current_prices:
            trailing_updates = ExecutionEngine.update_positions_trailing(acc, current_prices)
            for upd in trailing_updates:
                logger.info(f"📈 [Trailing Update]: {upd}")

            # 5. RECONCILIATION: биржевой стоп/тейк мог закрыть позицию без нас.
            # Для keyless research/paper-аккаунтов приватный API недоступен.
            if acc.api_key:
                reconciliation_updates = ExecutionEngine.reconcile_live_positions(acc, current_prices)
                for upd in reconciliation_updates:
                    logger.info(f"🧾 [Reconciliation]: {upd}")
                carry_recon = CarryEngine.reconcile_live_positions(acc)
                for msg in carry_recon.get('unhedged', []):
                    logger.critical(f"🚨 [Carry Reconciliation]: {msg}")
                for err in carry_recon.get('errors', []):
                    logger.error(f"🧾 [Carry Reconciliation]: {err}")

    finished = timezone.now()
    SystemHeartbeat.objects.update_or_create(
        name='market_data_scheduler',
        defaults={
            'last_seen': finished,
            'details': {
                'state': 'ok', 'mode': strategy_mode, 'execution_mode': execution_mode,
                'source': scheduler_source(),
                'pairs_updated': total_updated,
                'signals_found': signals_found, 'trades_opened': trades_opened,
                'proposals_created': proposals_created,
                'carry_opened': carry_opened, 'carry_marked': carry_marked,
                'duration_sec': round((finished - started).total_seconds(), 2),
            },
        },
    )
    logger.info(
        f"Scheduler complete: updated {total_updated} pairs, signals {signals_found}, "
        f"trades {trades_opened}, proposals {proposals_created}, "
        f"carry opened {carry_opened}, carry marked {carry_marked}."
    )
    return total_updated
