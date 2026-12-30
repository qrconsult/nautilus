import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.utils import timezone

from apps.core.models import SystemHeartbeat
from apps.core.build_info import build_details
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.accounts.models import UserTradingProfile, SystemGlobalSettings
from apps.market_data.services import CandleReadAttempt, CryptoCollector
from apps.strategies.resolver import (
    evaluate_active_strategy,
    evaluate_active_strategy_multitf,
    required_candle_timeframes,
)
from apps.strategies.carry_execution import CarryEngine


def scheduler_source() -> str:
    """Источник цикла: 'docker' для контейнера, 'in_app' для кнопок/потоков."""
    return os.getenv('NAUTILUS_SCHEDULER_SOURCE', 'in_app').strip() or 'in_app'


# Потолок одновременных запросов свечей к бирже: ждём ответ, а не считаем,
# поэтому потоки здесь работают. Запись в базу — только из главного потока.
MAX_CANDLE_WORKERS = 10

from apps.strategies.gate import ResearchGate
from apps.strategies.models import CarryPosition
from apps.strategies.orchestrator import Orchestrator
from apps.decision.arbiter import SignalArbiter
from apps.decision.influencer_context import InfluencerContextService
from apps.decision.services import LLMSanityChecker
from apps.decision.telegram import TelegramNotifier
from apps.risk.services import RiskManager
from apps.execution.models import Position, TradeProposal
from apps.execution.outcome_evaluator import SignalOutcomeEvaluator
from apps.execution.services import ExecutionEngine
from apps.market_data.quality import evaluation_cache

# У каждого потока свой клиент биржи, а значит и свой счётчик rate limit.
# Без общего ограничителя суммарная частота выросла бы в 10 раз — это путь
# к блокировке по IP. 20 запросов в секунду — прежний потолок одного клиента.
CANDLE_MIN_INTERVAL = 0.05
_candle_rate_lock = threading.Lock()
_candle_last_request = [0.0]


def _throttle_candle_request():
    """Не даёт десяти потокам вместе превысить частоту одного клиента."""
    with _candle_rate_lock:
        now = time.monotonic()
        wait = CANDLE_MIN_INTERVAL - (now - _candle_last_request[0])
        if wait > 0:
            time.sleep(wait)
            now = time.monotonic()
        _candle_last_request[0] = now


logger = logging.getLogger(__name__)


def _candle_writer_integration_enabled() -> bool:
    return bool(getattr(settings, "MDF_CANDLE_WRITER_INTEGRATION_ENABLED", False))


def _derivatives_writer_integration_enabled() -> bool:
    return bool(getattr(settings, "MDF_DERIV_WRITER_INTEGRATION_ENABLED", False))


def _record_contract_candle_attempt(collector, pair, timeframe, attempt, *,
                                    evaluation_time, collection_timestamp):
    """Bounded scheduler helper for a structured Candle read attempt.

    Excludes 12h and isolates failures per pair/timeframe; actual writes and
    observation routing remain in the service/writer contract path.
    """
    if timeframe == '12h':
        return 0
    try:
        save_attempt = getattr(collector, "save_candles_attempt", None)
        if callable(save_attempt):
            return save_attempt(
                pair, timeframe, attempt,
                evaluation_time=evaluation_time,
                collection_timestamp=collection_timestamp,
            )
        rows = getattr(attempt, "rows", None)
        if rows:
            return collector.save_candles(
                pair, timeframe, rows,
                evaluation_time=evaluation_time,
                collection_timestamp=collection_timestamp,
            )
        return 0
    except Exception as exc:
        logger.error(
            "Contract candle attempt failed for %s %s: %s",
            getattr(pair, "symbol", pair), timeframe, exc,
        )
        return 0


def _record_contract_candle_failure(collector, pair, timeframe, exc, *,
                                    evaluation_time, collection_timestamp):
    """Route a contract-mode fetch exception to a READ_* observation."""
    if timeframe == '12h':
        return 0
    reason = "READ_TIMEOUT" if isinstance(exc, TimeoutError) else "READ_ERROR"
    attempt = CandleReadAttempt(rows=[], reason_code=reason, detail=str(exc))
    return _record_contract_candle_attempt(
        collector, pair, timeframe, attempt,
        evaluation_time=evaluation_time,
        collection_timestamp=collection_timestamp,
    )


def rotate_stale_proposals(
    account,
    current_prices: dict | None = None,
    open_pair_ids: set[int] | None = None,
) -> list[dict]:
    """Archive PENDING proposals that expired, hit SL/TP, drifted >=75% to TP, or already have an open position."""
    from apps.market_data.models import DerivativesMetric

    pending = list(
        TradeProposal.objects.filter(account=account, status='PENDING')
        .select_related('pair')
    )
    if not pending:
        return []

    now = timezone.now()
    if open_pair_ids is None:
        open_pair_ids = (
            set(Position.objects.filter(account=account, status='OPEN').values_list('pair_id', flat=True))
            | set(CarryPosition.objects.filter(account=account, status='OPEN').values_list('pair_id', flat=True))
        )

    prices_map = current_prices or {}
    rotated: list[dict] = []
    for prop in pending:
        reason = ''
        if prop.expires_at <= now:
            reason = 'Истёк срок актуальности сигнала'
        elif prop.pair_id in open_pair_ids:
            reason = 'По монете уже открыта позиция'
        else:
            sym = prop.pair.symbol if prop.pair else ''
            raw_px = prices_map.get(sym)
            if raw_px is None and prop.pair_id:
                row = (
                    DerivativesMetric.objects.filter(pair_id=prop.pair_id)
                    .order_by('-timestamp')
                    .values_list('mark_price', 'timestamp')
                    .first()
                )
                if row and row[0] and row[1] and prop.created_at and row[1] >= prop.created_at - timedelta(minutes=2):
                    raw_px = row[0]

            if raw_px is not None:
                try:
                    cur = float(raw_px)
                    entry = float(prop.entry_price or 0)
                    stop = float(prop.stop_loss_price or 0)
                    tp = float(prop.take_profit_price) if prop.take_profit_price else 0.0
                except (TypeError, ValueError):
                    cur = entry = stop = tp = 0.0

                if cur > 0 and entry > 0 and stop > 0:
                    if prop.side == 'LONG':
                        if cur <= stop:
                            reason = 'Цена ушла ниже Stop-Loss — сетап отменён'
                        elif tp > 0 and cur >= tp:
                            reason = 'Цель Take-Profit уже достигнута без входа'
                        elif tp > entry and (cur - entry) / (tp - entry) >= 0.75:
                            reason = 'Цена уже прошла 75%+ пути к цели — вход с опозданием невыгоден'
                    elif prop.side == 'SHORT':
                        if cur >= stop:
                            reason = 'Цена ушла выше Stop-Loss — сетап отменён'
                        elif tp > 0 and cur <= tp:
                            reason = 'Цель Take-Profit уже достигнута без входа'
                        elif 0 < tp < entry and (entry - cur) / (entry - tp) >= 0.75:
                            reason = 'Цена уже прошла 75%+ пути к цели — вход с опозданием невыгоден'

        if reason:
            prop.status = 'EXPIRED'
            prop.decided_at = now
            prop.execution_error = reason[:300]
            prop.save(update_fields=['status', 'decided_at', 'execution_error'])
            rotated.append({'id': prop.id, 'symbol': prop.pair.symbol if prop.pair else '', 'reason': reason})

    return rotated


def _signal_gate_strategy(signal: dict, global_settings) -> str:
    """Ключ стратегии, под которым сохранён walk-forward для этого сигнала."""
    strategy_mode = str(getattr(global_settings, 'strategy_mode', '') or '')
    signal_strategy = str(signal.get('strategy') or '').strip()
    # В STUDIO_ACTIVE резолвер кладёт в сигнал id конфигурации
    # ("preset_triple_st"), а бэктесты и гейт работают с ключом
    # "studio_rules". Неправильный ключ блокировал ВСЕ сигналы.
    if strategy_mode == 'STUDIO_ACTIVE' or signal.get('source') == 'studio':
        return 'studio_rules'
    if signal_strategy in ('', 'AUTO', 'ALL'):
        return ResearchGate.strategy_for_mode(strategy_mode)
    return signal_strategy


def _signal_gate_timeframe(signal: dict, global_settings) -> str | None:
    """Таймфрейм для гейта. Он определён только у связки рабочего набора.

    В остальных режимах таймфрейм задаёт вызывающий код, и фильтр по нему
    изменил бы смысл существующих проверок.
    """
    if str(getattr(global_settings, 'strategy_mode', '') or '').upper() != 'WATCHLIST':
        return None
    return str(signal.get('timeframe') or '') or None


def _create_manual_signal_proposal(account, pair, signal: dict, influencer_ctx: dict | None = None):
    """Создаёт карточку ручного сигнала (без API-ключей) с риск-сайзингом, ротацией и дедупликацией."""
    # Единая точка проверки для всех путей создания карточек: планировщик,
    # ручной скан в терминале и материализация сигналов с радара.
    global_settings = SystemGlobalSettings.get_settings()
    # Research gate — предохранитель для реальных денег. На Testnet / демо
    # карточки создаются без бэктеста: иначе пары без walk-forward никогда
    # не дадут ни одной сделки, и статистику собрать невозможно.
    # research_only — аккаунт для сбора статистики: гейт на создание карточки
    # для него не применяется, LIVE всё равно закрыт отдельно.
    if (
        not getattr(account, 'is_testnet', True)
        and not getattr(account, 'research_only', False)
    ):
        gate = ResearchGate.evaluate(
            pair, global_settings,
            strategy=_signal_gate_strategy(signal, global_settings),
            timeframe=_signal_gate_timeframe(signal, global_settings),
        )
        if not gate.allowed:
            logger.info(
                f"[SIGNALS] Карточка {pair.symbol} не создана: research gate — {gate.reason}"
            )
            return None, Decimal('0'), Decimal('0')

    now = timezone.now()
    rotate_stale_proposals(account, current_prices={pair.symbol: signal.get('entry_price')})

    new_side = str(signal.get('action') or '').upper()
    new_strategy = str(signal.get('strategy') or '')
    new_tf = str(signal.get('timeframe') or '4h')
    new_sig_at = str(signal.get('signal_at') or '')

    existing_pending = list(
        TradeProposal.objects.filter(
            account=account, pair=pair, status='PENDING', expires_at__gt=now,
        )
    )
    for existing in existing_pending:
        ex_sig = existing.signal if isinstance(existing.signal, dict) else {}
        same_setup = (
            existing.side == new_side
            and str(ex_sig.get('strategy') or '') == new_strategy
            and str(ex_sig.get('timeframe') or '4h') == new_tf
            and (not new_sig_at or str(ex_sig.get('signal_at') or '') == new_sig_at)
        )
        if same_setup:
            return None, Decimal('0'), Decimal('0')
        existing.status = 'EXPIRED'
        existing.decided_at = now
        existing.execution_error = 'Заменён более свежим сигналом'
        existing.save(update_fields=['status', 'decided_at', 'execution_error'])

    entry = Decimal(str(signal['entry_price']))
    stop = Decimal(str(signal['stop_loss']))
    size_usd = ExecutionEngine.calculate_position_size(
        account, pair, entry, stop, policy=RiskManager.get_active_policy(),
    )
    arbiter = SignalArbiter.evaluate(signal, influencer_ctx=influencer_ctx, account=account)
    if signal.get('enforce_arbiter_veto') and arbiter.get('verdict') == 'VETO':
        logger.info(
            f"[SIGNALS] Карточка {pair.symbol} заблокирована SignalArbiter (VETO): "
            f"{'; '.join(arbiter.get('reasons') or [])}"
        )
        return None, Decimal('0'), Decimal('0')
    if arbiter.get('verdict') == 'REDUCE_50' and size_usd > 0:
        reduced = (size_usd * Decimal('0.5')).quantize(Decimal('0.01'))
        min_notional = Decimal(str(pair.min_notional or 0))
        if reduced >= min_notional:
            size_usd = reduced
    qty = (size_usd / entry).quantize(Decimal('0.000001')) if entry > 0 and size_usd > 0 else Decimal('0')
    macro_regime_val = str(((arbiter.get('fundamental_regime') or {}).get('macro_regime')) or '')[:16]

    from apps.execution.leverage import LeverageService

    stop_pct = signal.get('stop_pct')
    if stop_pct is None and entry > 0:
        stop_pct = float(abs(entry - stop) / entry * Decimal('100'))
    leverage_info = LeverageService.recommend(pair, stop_pct, settings=global_settings)

    ttl_hours = {'15m': 1, '1h': 1, '4h': 4, '12h': 12, '1d': 24}.get(new_tf, 1)
    proposal = TradeProposal.objects.create(
        account=account,
        pair=pair,
        mode='MANUAL',
        side=new_side,
        size_usd=size_usd if size_usd > 0 else Decimal('0'),
        entry_price=entry,
        stop_loss_price=stop,
        take_profit_price=Decimal(str(signal['take_profit'])) if signal.get('take_profit') else None,
        macro_regime=macro_regime_val,
        outcome_entry_type=signal.get('entry_type') or 'MARKET',
        reason=str(signal.get('reason', '')),
        signal={
            'strategy': new_strategy,
            'source': signal.get('source', ''),
            'params': signal.get('params') or {},
            'strategy_label': str(signal.get('strategy_label', '')),
            'timeframe': new_tf,
            'signal_at': new_sig_at,
            'step_r': signal.get('step_r'),
            'setup_strength': signal.get('setup_strength'),
            'stop_pct': signal.get('stop_pct'),
            'trailing_ladder': signal.get('trailing_ladder') or [],
            'metrics': signal.get('metrics') or {},
            'require_reduce_only_stop': bool(signal.get('require_reduce_only_stop', False)),
            'enforce_arbiter_veto': bool(signal.get('enforce_arbiter_veto', False)),
            'influencer_summary': (influencer_ctx or {}).get('summary_line', ''),
            'influencer_bias': (influencer_ctx or {}).get('bias', ''),
            'arbiter': arbiter,
            'recommended_leverage': leverage_info['leverage'],
            'leverage_reason': leverage_info['reason'],
            'qty': str(qty),
        },
        expires_at=now + timedelta(hours=ttl_hours),
    )
    return proposal, size_usd, qty


def _pairs_that_must_stay(
    account, limit: int = 0, strategy_mode: str = '',
) -> tuple[set[int], int] | None:
    """
    Пары, которые нельзя выкинуть из цикла ради ликвидности.

    По ним открыта позиция, висит карточка или ещё не посчитан исход. Цена
    такой пары обязана обновляться каждый цикл: иначе трейлинг-стоп, проверка
    стопа и учёт PnL по открытой сделке молча перестают работать.

    В режиме рабочего набора сюда же попадают все пары плана: если связка
    выпадет из отбора по ликвидности, её сигнал не посчитается, и набор молча
    перестанет торговать.

    Возвращает (пары, сколько карточек не поместилось) либо None, если список
    определить не удалось. None — это сигнал «не отбирай пары вовсе»: ошибка
    запроса не должна включать отбор без защиты, иначе возвращается ровно та
    ошибка, от которой эта функция и защищает.
    """
    must_stay: set[int] = set()
    # Открытые позиции важнее всего: их цена нужна для стопа прямо сейчас.
    try:
        must_stay.update(
            Position.objects.filter(account=account, status='OPEN')
            .values_list('pair_id', flat=True)
        )
    except Exception as exc:
        logger.warning("Не удалось прочитать открытые позиции: %s", exc)
        return None
    if str(strategy_mode or '').upper() == 'WATCHLIST':
        try:
            from apps.strategies.models import SignalPlanLink

            must_stay.update(
                SignalPlanLink.objects.filter(pair__exchange=account, is_enabled=True)
                .values_list('pair_id', flat=True)
            )
        except Exception as exc:
            logger.warning("Не удалось прочитать рабочий набор: %s", exc)
            return None
    try:
        must_stay.update(
            CarryPosition.objects.filter(account=account, status='OPEN')
            .values_list('pair_id', flat=True)
        )
    except Exception as exc:
        logger.warning("Не удалось прочитать открытые кэрри-позиции: %s", exc)
        return None
    try:
        # Сортировка по сроку жизни карточки: усечение обязано задевать те,
        # что истекают позже всех. Сортировка по id всегда оставляла бы в
        # цикле одни и те же карточки, а остальные не получали бы ни цены,
        # ни свечей — их исход так и записался бы как «истекла».
        # list(), а не sorted(): sorted() отсортировал бы сами pair_id и стёр
        # порядок из базы.
        proposals = list(
            TradeProposal.objects.filter(account=account, outcome_is_final=False)
            .order_by('expires_at', 'id')
            .values_list('pair_id', flat=True)
        )
    except Exception as exc:
        logger.warning("Не удалось прочитать незавершённые карточки: %s", exc)
        return None

    # Карточки ограничены: если оценка исходов застряла, они копятся и тихо
    # съедают весь выигрыш от отбора по ликвидности.
    extra = [pid for pid in proposals if pid not in must_stay]
    truncated = 0
    if limit and len(extra) > limit:
        truncated = len(extra) - limit
        logger.warning(
            "Незавершённых карточек %d, в цикл берутся первые %d "
            "(с ближайшим сроком), отложено %d",
            len(extra), limit, truncated,
        )
        extra = extra[:limit]
    must_stay.update(extra)
    return must_stay, truncated


def run_market_data_scheduler(*, include_study=True):
    """
    Фоновый автопилотный цикл:
    1. Сбор свечей, Funding Rate и OI по всем монетам (строго в рамках своей биржи).
    2. Сопровождение открытых позиций: Trailing-Stop & Breakeven (включая MANUAL-алерты).
    3. Сигнальный режим (SIGNALS) или автопилот (EXPERT / HYBRID / YOLO).
    4. Оповещения в Telegram и heartbeat для watchdog.
    """
    from scheduler_safety.integration.context import (
        heartbeat_lease_fields,
        require_lease_checkpoint,
    )

    lease = require_lease_checkpoint('market_data_cycle_start')
    lease_details = lease.heartbeat_fields() if lease is not None else {}

    started = timezone.now()
    use_contract_writer = _candle_writer_integration_enabled()
    use_deriv_contract_writer = _derivatives_writer_integration_enabled()
    contract_evaluation_time = started if use_contract_writer else None
    accounts = ExchangeAccount.objects.filter(is_active=True, kill_switch_active=False)
    profiles = UserTradingProfile.objects.all()
    global_settings = SystemGlobalSettings.get_settings()
    strategy_mode = global_settings.strategy_mode
    execution_mode = global_settings.execution_mode
    influencer_ctx = InfluencerContextService.get_recent_context(limit=10)
    total_updated = 0
    signals_found = 0
    trades_opened = 0
    proposals_created = 0
    proposals_rotated = 0
    proposals_skipped_by_limit = 0
    carry_opened = 0
    carry_marked = 0
    pairs_selected = 0
    pairs_skipped = 0
    protected_truncated = 0
    snapshot_ms = 0
    snapshot_ok = True
    snapshot_symbols = 0

    # Признак «снимок недоступен» переносится в запись «идёт»: иначе он мигал
    # бы каждый цикл (в начале цикла его ещё нет) и не был бы виден, если цикл
    # упал посередине и остался в состоянии running.
    previous_hb = SystemHeartbeat.objects.filter(name='market_data_scheduler').first()
    previous_details = (previous_hb.details if previous_hb else {}) or {}
    running_details = {
        'state': 'running', 'mode': strategy_mode, 'execution_mode': execution_mode,
        'source': scheduler_source(),
        'pid': os.getpid(),
        'interval_min': 5,
        # Lease identity is fencing/observability evidence for the resolver.
        **lease_details,
        # Версия кода процесса и папка запуска: по ним видно, что воркер
        # работает со старой копией, а не что в коде ошибка.
        **build_details(),
    }
    if 'snapshot_ok' in previous_details:
        running_details['snapshot_ok'] = previous_details['snapshot_ok']
        running_details['snapshot_symbols'] = previous_details.get('snapshot_symbols', 0)

    SystemHeartbeat.objects.update_or_create(
        name='market_data_scheduler',
        defaults={'last_seen': started, 'details': running_details},
    )

    for acc in accounts:
        require_lease_checkpoint(f'account:{acc.pk}')
        all_pairs = list(TradingPair.objects.filter(exchange=acc, is_active=True))
        if not all_pairs:
            continue

        try:
            collector = CryptoCollector(acc.exchange_id, acc)
        except Exception as e:
            logger.error(f"Не удалось инициализировать сборщик для {acc}: {e}")
            continue

        # 1. Снимок рынка: один запрос отдаёт цену, оборот, фандинг и OI
        # по всем инструментам сразу, вместо трёх запросов на каждую пару.
        t_snapshot = time.perf_counter()
        snapshot = collector.fetch_market_snapshot()
        snapshot_ms += int((time.perf_counter() - t_snapshot) * 1000)
        snapshot_symbols += len(snapshot)
        if not snapshot:
            # Биржа недоступна или эндпоинт изменился: цикл пойдёт по старому
            # пути (запрос на каждую пару) и заметно удлинится. Это видно в
            # heartbeat как snapshot_ok = False, а не «всё хорошо».
            snapshot_ok = False
            logger.warning(
                "[SIGNALS] снимок рынка пуст для %s: обход %d пар по одной",
                acc.name, len(all_pairs),
            )

        def _turnover(pair):
            row = snapshot.get(pair.symbol) or {}
            try:
                return float(row.get('turnover_24h') or 0)
            except (TypeError, ValueError):
                return 0.0

        raw_limit = global_settings.max_pairs_by_liquidity
        if raw_limit is None:
            # Старая строка настроек без колонки: ведём себя как по умолчанию,
            # а не как «без ограничения» — иначе цикл тихо уходит за 5 минут.
            raw_limit = 150
        liquidity_limit = max(0, int(raw_limit))
        if snapshot and liquidity_limit and len(all_pairs) > liquidity_limit:
            # Порядок обхода — от ликвидных к неликвидным, независимо от того,
            # сработал ли лимит: так карточки создаются по одним и тем же парам.
            all_pairs.sort(key=_turnover, reverse=True)
            pairs = all_pairs[:liquidity_limit]
            # Пары, которые нельзя терять из цикла: по ним открыты позиции,
            # висят карточки или ещё считается исход. Без их цены трейлинг-стоп,
            # проверка стопа и учёт PnL по открытой сделке просто не выполняются.
            protected = _pairs_that_must_stay(
                acc, limit=liquidity_limit, strategy_mode=strategy_mode,
            )
            if protected is None:
                # Список определить не удалось. Отбирать пары без защиты
                # нельзя: это ровно та ошибка, от которой он и защищает.
                # Лучше длинный цикл, чем незамеченный пропуск стопа.
                logger.error(
                    "[SIGNALS] отбор по ликвидности отключён: не удалось "
                    "определить пары с открытыми позициями",
                )
                pairs = all_pairs
            else:
                must_stay, truncated_here = protected
                protected_truncated += truncated_here
                pairs.extend(p for p in all_pairs[liquidity_limit:] if p.id in must_stay)
            # Сравнение по id: у моделей Django __eq__ медленный, а список
            # пар доходит до тысячи — сравнение объектов дало бы квадрат.
            pair_ids = {p.id for p in pairs}
            dropped = [p for p in all_pairs[liquidity_limit:] if p.id not in pair_ids]
            if dropped:
                logger.info(
                    "[SIGNALS] вне отбора по ликвидности (%d пар): %s",
                    len(dropped), ', '.join(p.symbol for p in dropped[:10]),
                )
            ghosts = [p.symbol for p in pairs if p.symbol not in snapshot]
            if ghosts:
                logger.warning(
                    "[SIGNALS] нет в снимке рынка (%d пар): %s",
                    len(ghosts), ', '.join(ghosts[:10]),
                )
        else:
            # Пустой снимок — биржа недоступна или эндпоинт изменился.
            # Отбирать «первые 150» по нулевому обороту нельзя: обходим все пары.
            if snapshot:
                all_pairs.sort(key=_turnover, reverse=True)
            pairs = all_pairs
            ghosts = [p.symbol for p in pairs if p.symbol not in snapshot] if snapshot else []
            if ghosts:
                logger.warning(
                    "[SIGNALS] нет в снимке рынка (%d пар): %s",
                    len(ghosts), ', '.join(ghosts[:10]),
                )
        pairs_selected += len(pairs)
        pairs_skipped += len(all_pairs) - len(pairs)

        current_prices = {}
        carry_prices = {}
        metric_by_pair = {}
        candle_work = []
        # Кандидаты в карточки: за один цикл их может быть сотни, а создать
        # нужно только самые сильные — иначе статистика размывается по рынку.
        signal_candidates = []

        from apps.market_data.models import Candle, DerivativesMetric
        from apps.market_data.derivatives_writer import DerivativesWriteOutcome
        from apps.market_data.quality import closed_candle_cutoff, evaluation_cache

        needed_tfs = list(required_candle_timeframes(strategy_mode, account=acc))
        if strategy_mode != 'CARRY_ONLY':
            for tf_extra in ('1h', '4h', '12h', '1d'):
                if tf_extra not in needed_tfs:
                    needed_tfs.append(tf_extra)
        if use_contract_writer:
            needed_tfs = [tf for tf in needed_tfs if tf != '12h']

        # 2. Метрики — из готового снимка, без запросов по каждой паре.
        # Здесь же решаем, какие свечи надо догрузить.
        for pair in pairs:
            try:
                snapshot_row = snapshot.get(pair.symbol)
                deriv_kwargs = {'snapshot_row': snapshot_row}
                if use_deriv_contract_writer:
                    deriv_kwargs['collection_timestamp'] = timezone.now()
                    if snapshot_row is None:
                        # Per-pair network reads happen inside the collector;
                        # evaluate only after they have completed.
                        deriv_kwargs['evaluation_time_provider'] = lambda: timezone.now()
                    else:
                        # Snapshot collection has completed; evaluate at/after
                        # the exchange event time instead of using cycle start.
                        deriv_kwargs['evaluation_time'] = deriv_kwargs['collection_timestamp']
                metric = collector.fetch_and_save_derivatives(
                    pair.symbol, acc, **deriv_kwargs,
                )
                if isinstance(metric, DerivativesWriteOutcome):
                    # The contract outcome identifies the saved row; it is not
                    # itself a DerivativesMetric and has no price fields.
                    metric = (
                        DerivativesMetric.objects.filter(pk=metric.metric_id).first()
                        if metric.metric_id is not None else None
                    )
                if metric is not None:
                    metric_by_pair[pair.id] = metric
                total_updated += 1

                if metric and metric.mark_price:
                    current_prices[pair.symbol] = metric.mark_price
                spot_price = getattr(metric, 'spot_price', None) if metric else None
                if metric and metric.mark_price and spot_price:
                    carry_prices[pair.symbol] = (
                        spot_price, metric.mark_price,
                        getattr(metric, 'funding_rate', None),
                    )

                # 300, а не 220: одна свеча формирующаяся и отбрасывается
                # quality-фильтром, EMA200 должна остаться прогретой.
                for tf_need in needed_tfs:
                    limit_need = 300 if tf_need == '1h' else 260
                    cutoff_need = closed_candle_cutoff(tf_need)
                    already_fresh = (
                        Candle.objects.filter(pair=pair, timeframe=tf_need, timestamp__gte=cutoff_need).exists()
                        and Candle.objects.filter(pair=pair, timeframe=tf_need).count() >= 220
                    )
                    if not already_fresh:
                        candle_work.append((pair, tf_need, limit_need))
            except Exception as pe:
                logger.error(f"Ошибка сбора для {pair.symbol}: {pe}")

        # 3. Свечи: сеть — в потоках, запись — только из главного потока.
        # SQLite не терпит параллельной записи, поэтому параллелится ожидание.
        # Клиент CCXT хранит состояние (счётчик rate limit, сессию) и не
        # рассчитан на общий доступ, поэтому у каждого потока свой клиент.
        # Привязка именно к потоку, а не к задаче: ThreadPoolExecutor не даёт
        # соответствия «задача -> поток», и клиент, привязанный к задаче,
        # оказывается у двух потоков сразу.
        if candle_work:
            thread_clients = threading.local()
            closed_clients = []
            # Загрузка каталога рынков (load_markets) у каждого нового клиента —
            # это запрос к бирже. Создаём клиентов по очереди: иначе десять
            # потоков дают залп из десяти запросов мимо ограничителя.
            client_creation_lock = threading.Lock()

            def _client_for_thread():
                client = getattr(thread_clients, 'client', None)
                if client is None:
                    # Ошибку не глотаем: общий клиент на несколько потоков —
                    # это ровно та поломка, ради которой у потока свой.
                    with client_creation_lock:
                        client = CryptoCollector(acc.exchange_id, acc)
                    closed_clients.append(client)
                    thread_clients.client = client
                return client

            def _fetch(symbol, tf, limit):
                _throttle_candle_request()
                client = _client_for_thread()
                if use_contract_writer:
                    return client.fetch_ohlcv_rows_attempt(symbol, tf, limit)
                return client.fetch_ohlcv_rows(symbol, tf, limit)

            try:
                with ThreadPoolExecutor(max_workers=MAX_CANDLE_WORKERS) as pool:
                    futures = {
                        pool.submit(_fetch, pair.symbol, tf, limit): (pair, tf)
                        for pair, tf, limit in candle_work
                    }
                    for future in as_completed(futures):
                        pair, tf = futures[future]
                        try:
                            result = future.result()
                        except Exception as exc:
                            logger.warning("Свечи %s %s не загружены: %s", pair.symbol, tf, exc)
                            if use_contract_writer:
                                try:
                                    _record_contract_candle_failure(
                                        collector, pair, tf, exc,
                                        evaluation_time=contract_evaluation_time,
                                        collection_timestamp=timezone.now(),
                                    )
                                except Exception as obs_exc:
                                    logger.error("Свечи %s %s наблюдение не записано: %s", pair.symbol, tf, obs_exc)
                            continue
                        # Пишем сразу, пока следующая пачка ещё грузится: память
                        # держит одну пару, а не весь цикл.
                        if use_contract_writer:
                            try:
                                _record_contract_candle_attempt(
                                    collector, pair, tf, result,
                                    evaluation_time=contract_evaluation_time,
                                    collection_timestamp=timezone.now(),
                                )
                            except Exception as exc:
                                # Одна пара не должна ронять весь цикл и
                                # оставлять heartbeat в состоянии «идёт».
                                logger.error("Свечи %s %s не сохранены: %s", pair.symbol, tf, exc)
                        elif result:
                            try:
                                collector.save_candles(pair, tf, result)
                            except Exception as exc:
                                # Одна пара не должна ронять весь цикл и
                                # оставлять heartbeat в состоянии «идёт».
                                logger.error("Свечи %s %s не сохранены: %s", pair.symbol, tf, exc)
            finally:
                for client in closed_clients:
                    try:
                        client.exchange.close()
                    except Exception:
                        pass

        # 4. Оценка стратегии и карточки — по прежней логике.
        for pair in pairs:
            try:
                metric = metric_by_pair.get(pair.id)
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

                # 2. Единый резолвер стратегии (учитывает STUDIO_ACTIVE, AUTO и все встроенные режимы).
                with evaluation_cache():
                    if execution_mode == 'SIGNALS' and strategy_mode in ('AUTO', 'ALL'):
                        signal = evaluate_active_strategy_multitf(
                            pair, acc, global_settings, timeframes=('4h', '1h', '12h', '1d'),
                        )
                    else:
                        signal = evaluate_active_strategy(pair, acc, global_settings)

                if signal.get('action') not in ['LONG', 'SHORT']:
                    continue

                # Проверка research-одобрения живёт в _create_manual_signal_proposal:
                # она покрывает и планировщик, и ручной скан, и материализацию.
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
                    # Карточку создаём не сразу: за цикл сигналов может быть
                    # несколько сотен. Отбор по силе сетапа — после обхода пар.
                    signal_candidates.append((pair, signal))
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

                    if trade_mode == 'LIVE' and getattr(acc, 'research_only', False):
                        logger.warning(
                            f"Аккаунт {acc.name} помечен как исследовательский: "
                            f"LIVE запрещён, сделка исполнена в PAPER."
                        )
                        trade_mode = 'PAPER'

                    if trade_mode == 'LIVE':
                        gate = ResearchGate.evaluate(
                            pair, global_settings,
                            strategy=ResearchGate.strategy_for_mode(strategy_mode),
                            timeframe=_signal_gate_timeframe(signal, global_settings),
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
                    arbiter_verdict = None
                    if signal.get('enforce_arbiter_veto'):
                        arbiter_verdict = SignalArbiter.evaluate(
                            signal, influencer_ctx=influencer_ctx, account=acc,
                        )
                        verdict_code = arbiter_verdict.get('verdict')
                        if verdict_code == 'VETO':
                            logger.info(
                                f"🛑 Автопилот: SignalArbiter наложил VETO на {signal['action']} {pair.symbol}"
                            )
                            continue
                        if verdict_code == 'REDUCE_50' and size_usd > 0:
                            reduced = (size_usd * Decimal('0.5')).quantize(Decimal('0.01'))
                            if reduced >= Decimal(str(pair.min_notional or 0)):
                                size_usd = reduced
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
                            outcome_entry_type=signal.get('entry_type') or 'MARKET',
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
                                'require_reduce_only_stop': bool(signal.get('require_reduce_only_stop', False)),
                                'enforce_arbiter_veto': bool(signal.get('enforce_arbiter_veto', False)),
                                **({'arbiter': arbiter_verdict} if arbiter_verdict is not None else {}),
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
                            mode=trade_mode,
                            require_reduce_only_stop=bool(signal.get('require_reduce_only_stop', False)),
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

        # 2b. Отбор карточек: из всех сигналов цикла создаём только самые
        # сильные сетапы. Лимит 0 означает «без ограничения».
        if execution_mode == 'SIGNALS' and signal_candidates:
            card_limit = max(0, int(global_settings.max_signal_cards_per_cycle or 0))
            ranked = sorted(
                signal_candidates,
                key=lambda item: float(item[1].get('setup_strength') or 0.0),
                reverse=True,
            )
            if card_limit:
                selected = ranked[:card_limit]
                proposals_skipped_by_limit += len(ranked) - len(selected)
            else:
                selected = ranked
            logger.info(
                f"[SIGNALS] сигналов за цикл: {len(ranked)}, "
                f"к созданию: {len(selected)} (лимит {card_limit or 'нет'})"
            )
            for pair, signal in selected:
                try:
                    proposal, size_usd, qty = _create_manual_signal_proposal(
                        acc, pair, signal, influencer_ctx=influencer_ctx,
                    )
                except Exception as card_exc:
                    logger.error(f"Ошибка создания карточки для {pair.symbol}: {card_exc}")
                    continue
                if proposal is not None:
                    proposals_created += 1
                    logger.warning(
                        f"📡 [SIGNALS] Карточка сигнала #{proposal.id}: {signal['action']} {pair.symbol} "
                        f"(объём ${size_usd}, стоп {signal['stop_loss']:.4f}, "
                        f"сила {signal.get('setup_strength')})"
                    )
                    TelegramNotifier.send_signal_alert(
                        signal,
                        size_usd=size_usd if size_usd > 0 else None,
                        qty=qty if qty > 0 else None,
                        influencer_ctx=influencer_ctx,
                    )
        signal_candidates = []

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

        # 3c. Ротация устаревших / пробитых по стопу или тейку заявок, даже если новых сигналов не было
        rotated_now = rotate_stale_proposals(acc, current_prices=current_prices)
        proposals_rotated += len(rotated_now)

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

        # 6. Пост-оценка архивных и активных сигналов (Self-Check) после трейлинга и сверки
        try:
            with evaluation_cache():
                SignalOutcomeEvaluator.evaluate_account(acc)
        except Exception as eval_exc:
            logger.warning("SignalOutcomeEvaluator failed for %s: %s", acc, eval_exc)

        if strategy_mode != 'CARRY_ONLY':
            from apps.strategies.snapshots import RadarSnapshotService

            snapshot_modes = {
                RadarSnapshotService.effective_strategy_mode(global_settings),
                strategy_mode,
                'AUTO',
                'ALL',
            }
            try:
                RadarSnapshotService.refresh_for_account(
                    acc,
                    pairs=list(pairs),
                    strategy_modes=snapshot_modes,
                    global_settings=global_settings,
                    metric_by_pair=metric_by_pair,
                )
            except Exception as snap_exc:
                logger.warning("RadarSnapshot refresh failed for %s: %s", acc, snap_exc)

        if include_study and execution_mode == 'SIGNALS' and acc.pk == 1:
            from apps.market_data.study import collect_study

            try:
                collect_study(acc, all_pairs, global_settings, CryptoCollector)
            except Exception as exc:
                logger.warning('BTC/ETH study skipped: %s', exc)

    finished = timezone.now()
    require_lease_checkpoint('heartbeat_final')
    final_lease_details = (
        lease.heartbeat_fields() if lease is not None else heartbeat_lease_fields()
    )
    SystemHeartbeat.objects.update_or_create(
        name='market_data_scheduler',
        defaults={
            'last_seen': finished,
            'details': {
                'state': 'ok', 'mode': strategy_mode, 'execution_mode': execution_mode,
                'source': scheduler_source(),
                'pid': os.getpid(),
                'interval_min': 5,
                **final_lease_details,
                'pairs_updated': total_updated,
                'pairs_selected': pairs_selected,
                'pairs_skipped': pairs_skipped,
                'protected_truncated': protected_truncated,
                'snapshot_ms': snapshot_ms,
                'snapshot_ok': snapshot_ok,
                'snapshot_symbols': snapshot_symbols,
                'signals_found': signals_found, 'trades_opened': trades_opened,
                'proposals_created': proposals_created,
                'proposals_rotated': proposals_rotated,
                'proposals_skipped_by_limit': proposals_skipped_by_limit,
                'carry_opened': carry_opened, 'carry_marked': carry_marked,
                'duration_sec': round((finished - started).total_seconds(), 2),
                **build_details(),
            },
        },
    )
    logger.info(
        f"Scheduler complete: updated {total_updated} pairs, signals {signals_found}, "
        f"trades {trades_opened}, proposals {proposals_created}, "
        f"carry opened {carry_opened}, carry marked {carry_marked}."
    )
    return total_updated
