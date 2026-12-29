import logging
import uuid
from datetime import datetime, timedelta, timezone as dt_timezone
from urllib.parse import quote
from decimal import Decimal, InvalidOperation
import ccxt
from django.conf import settings as django_settings
from django.core.exceptions import ObjectDoesNotExist
from django.core.management import call_command
from django.shortcuts import render, redirect
from django.http import JsonResponse
from django.db import transaction
from django.db.models import Count, Max, Q
from django.utils import timezone
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from apps.accounts.models import UserTradingProfile, SystemGlobalSettings
from apps.accounts.services import (
    safe_int,
    update_account_deposit_and_risk,
    update_exchange_credentials,
    update_telegram_settings,
)
from apps.core.runtime_manager import RuntimeServiceManager
from apps.core.scheduler_worker import read_launch
from apps.core.build_info import describe_stale_process
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.exchanges.health import ExchangeHealth
from apps.market_data.quality import DataQualityChecker, fetch_latest_metrics_for_pairs
from apps.market_data.models import DerivativesMetric
from apps.market_data.services import CryptoCollector
from apps.execution.models import Position, Order, TradeProposal
from apps.execution.outcome_evaluator import FINAL_OUTCOME_STATUSES, SignalOutcomeEvaluator
from apps.execution.verdict_stats import (
    count_outcomes as _plan_live_counts,
    empty_shadow_summary as _empty_shadow_summary,
    profit_factor as _live_profit_factor,
    shadow_summary as _plan_shadow_summary,
)
from apps.risk.services import RiskManager
from apps.execution.services import ExecutionEngine
from apps.strategies.services import (
    FundingOISqueezeStrategy,
    MeanReversionStrategy,
    ModerateTrendStrategy,
    TrendBreakoutStrategy,
    TripleSuperTrendStrategy,
    VolatilitySqueezeStrategy,
    build_trailing_ladder,
)
from apps.strategies.dsr import effective_dsr
from apps.strategies.gate import ResearchGate
from apps.strategies.orchestrator import Orchestrator
# Keep CarryAnalyzer importable from views: cross-page QA tests patch its scan
# to isolate page renders. The radar itself now reads CarryEngine via CarryRadarService.
from apps.strategies.carry import CarryAnalyzer  # noqa: F401
from apps.strategies.carry_radar import CarryRadarService
from apps.strategies.lab_jobs import LabJobManager
from apps.strategies.models import (
    BacktestResult, CarryPosition, LabJob, RadarSnapshot, SignalPlanLink, SignalValidation,
)
# Keep the engine importable from views: tests patch it to prove research is async.
from apps.strategies.backtest import BacktestEngine
from apps.strategies.resolver import (
    VALID_RADAR_TIMEFRAMES,
    _evaluate_candidates,
    evaluate_active_strategy,
    evaluate_active_strategy_multitf,  # noqa: F401 - tests check for accidental scans on GET
)
from apps.strategies.snapshots import RadarSnapshotService
from apps.strategies.studio import StrategyStudioService
from apps.strategies.watchlist import PLAN_STRATEGY_LABELS
from apps.core.models import SystemHeartbeat
from apps.execution.models import ReconciliationEvent
from apps.execution.models import SignalIdea
from apps.execution.signal_review import (
    attach_latest_reviews, build_signal_lists, latest_by_plan, manual_card_passes, summarize_ideas,
)
from apps.decision.influencer_context import InfluencerContextService
from apps.decision.services import LLMSanityChecker
from apps.decision.telegram import TelegramNotifier
from apps.market_data.tasks import _create_manual_signal_proposal, rotate_stale_proposals


logger = logging.getLogger(__name__)


# Lab pages must say how old the data behind their numbers is. One day is the
# shared threshold for the «устарело» badge on all four lab pages.
FRESHNESS_MAX_AGE = timedelta(days=1)
LIVE_SCANS_PAGE_SIZE = 25
CARRY_PAGE_SIZE = 50
ARCHIVE_PAGE_SIZE = 50
ARCHIVE_FILTERS = ('all', 'win', 'loss', 'taken', 'missed')
_ARCHIVE_RETURN_STATUSES = tuple(
    status for status in sorted(FINAL_OUTCOME_STATUSES) if status != 'BREAKEVEN'
)


def _archive_filter_q(filter_key: str):
    """SQL filter matching the archive's existing outcome win/loss semantics."""
    if filter_key == 'win':
        return Q(outcome_status__in=_ARCHIVE_RETURN_STATUSES) & (
            Q(outcome_pnl_usd__gt=0)
            | Q(
                outcome_pnl_usd__isnull=True,
                outcome_status__in=('TP_HIT', 'TRAILING_PROFIT', 'TIME_EXIT_WIN'),
            )
        )
    if filter_key == 'loss':
        return Q(outcome_status__in=_ARCHIVE_RETURN_STATUSES) & (
            Q(outcome_pnl_usd__lte=0)
            | Q(
                outcome_pnl_usd__isnull=True,
                outcome_status__in=('SL_HIT', 'TIME_EXIT_LOSS'),
            )
        )
    if filter_key == 'taken':
        return Q(status='CONFIRMED')
    if filter_key == 'missed':
        return ~Q(status='CONFIRMED')
    return Q()


def _as_of_iso(value) -> str | None:
    """Normalise a datetime-like value into the ISO string exposed to templates."""
    if value is None:
        return None
    if hasattr(value, 'isoformat'):
        return value.isoformat()
    return str(value) or None


def _freshness_warning(data_as_of: str | None, now=None) -> str:
    """Return a warning when the data is older than one day, otherwise ''."""
    if not data_as_of:
        return ''
    try:
        ts = datetime.fromisoformat(data_as_of)
    except (TypeError, ValueError):
        return ''
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=dt_timezone.utc)
    if ((now or timezone.now()) - ts) > FRESHNESS_MAX_AGE:
        return 'Данные старше 1 суток — обновите источник перед принятием решения.'
    return ''


def _pair_or_empty(pair) -> str:
    """Безопасное получение symbol: POST-обработчики не должны падать, если пара не выбрана."""
    return pair.symbol if pair else ""


def _signals_passed_empty_reason(account, plan_links, plan_other_account, groups, raw_proposals):
    """Explain why the Passed tab is empty without changing the admission rules.

    This is an explanatory helper only: it reads existing plan links/validation
    state and returns a small view model for the template.
    """
    if groups.get('passed'):
        return None

    enabled_links = [link for link in plan_links if getattr(link, 'is_enabled', False)]
    if not enabled_links:
        detail = (
            f'Для счёта «{account.name}» не включена ни одна связка рабочего набора '
            '(SignalPlanLink). Без рабочего набора карточка не может пройти проверку.'
        )
        if plan_other_account is not None:
            detail += f' Рабочий набор настроен на счёте «{plan_other_account.name}».'
            return {
                'code': 'no_plan_links',
                'title': 'Почему прошедших проверку карточек нет',
                'detail': detail,
                'action_label': f'Открыть счёт «{plan_other_account.name}»',
                'action_url': f'/signals/?account_id={plan_other_account.id}&tab=passed',
            }
        return {
            'code': 'no_plan_links',
            'title': 'Почему прошедших проверку карточек нет',
            'detail': detail,
            'action_label': 'Перейти в наблюдение',
            'action_url': f'/signals/?account_id={account.id}&tab=observed',
        }

    pair_ids = {link.pair_id for link in enabled_links}
    validations = latest_by_plan(SignalValidation, pair_ids)
    matched = [
        validations.get((link.pair_id, link.strategy, link.timeframe))
        for link in enabled_links
    ]
    if not any(validation is not None for validation in matched):
        return {
            'code': 'no_validation',
            'title': 'Почему прошедших проверку карточек нет',
            'detail': (
                f'В рабочем наборе счёта «{account.name}» включено связок: {len(enabled_links)}, '
                'но для них нет результатов walk-forward проверки (SignalValidation). '
                'Пока проверка не выполнена, карточки остаются в наблюдении.'
            ),
            'action_label': 'Открыть Research Gate',
            'action_url': f'/research/?account_id={account.id}',
        }

    failed = [v for v in matched if v is not None and v.status != 'PASSED']
    if not any(v is not None and v.status == 'PASSED' for v in matched):
        first_reason = next(
            (str(getattr(v, 'failure_reason', '') or '').strip() for v in failed
             if str(getattr(v, 'failure_reason', '') or '').strip()),
            '',
        )
        detail = (
            f'Последняя walk-forward проверка по связкам счёта «{account.name}» не пройдена: '
            f'PASSED 0 из {len(enabled_links)} связок.'
        )
        if first_reason:
            detail += f' Причина: {first_reason}'
        return {
            'code': 'validation_failed',
            'title': 'Почему прошедших проверку карточек нет',
            'detail': detail,
            'action_label': 'Открыть Research Gate',
            'action_url': f'/research/?account_id={account.id}',
        }

    pending_count = len(raw_proposals or [])
    detail = (
        'Walk-forward проверки для рабочего набора есть, но ни одна карточка не прошла '
        'правила допуска Research Gate.'
    )
    if pending_count:
        detail += f' В наблюдении ожидают решения pending-заявок: {pending_count}.'
    return {
        'code': 'gate_rejected',
        'title': 'Почему прошедших проверку карточек нет',
        'detail': detail,
        'action_label': 'Перейти в наблюдение',
        'action_url': f'/signals/?account_id={account.id}&tab=observed',
    }


def _signals_breakdown(raw_proposals, groups):
    """Read-only counters for the Signals Desk categories.

    Pending and Observed cards intentionally overlap: a pending proposal may be
    in observation because it has not passed the gate. Total Observed is the
    unique observed set = observed cards + radar ideas.
    """
    observed_rows = list(groups.get('observed') or [])
    passed_rows = list(groups.get('passed') or [])
    observed_cards = [row for row in observed_rows if row.get('obj')]
    radar_ideas = [row for row in observed_rows if not row.get('obj')]
    pending_proposals = list(raw_proposals or [])
    pending_ids = {
        getattr(prop, 'pk', None) for prop in pending_proposals
        if getattr(prop, 'pk', None) is not None
    }
    observed_card_ids = {
        getattr(row['obj'], 'pk', None) for row in observed_cards
        if getattr(row['obj'], 'pk', None) is not None
    }
    passed_card_ids = {
        getattr(row['obj'], 'pk', None) for row in passed_rows
        if getattr(row['obj'], 'pk', None) is not None
    }
    return {
        'pending_total': len(pending_proposals),
        'passed_total': len(passed_card_ids),
        'observed_cards_total': len(observed_cards),
        'radar_ideas_total': len(radar_ideas),
        'observed_total': len(observed_rows),
        'pending_observed_overlap': len(pending_ids & observed_card_ids),
        'pending_passed_overlap': len(pending_ids & passed_card_ids),
    }


def _scan_details_fragment_context(account, pair, request_get):
    """Read-only tf_matrix payload for one radar row (lazy detail fragment)."""
    raw_tf = str(request_get.get('radar_tf') or 'ALL').strip()
    radar_tf = raw_tf if raw_tf in VALID_RADAR_TIMEFRAMES else 'ALL'
    settings = SystemGlobalSettings.get_settings()
    radar_strategy = str(
        request_get.get('radar_strategy') or settings.strategy_mode or 'AUTO'
    ).strip().upper() or 'AUTO'
    snap = (
        RadarSnapshot.objects.filter(
            account=account, pair=pair, strategy_mode=radar_strategy,
        )
        .order_by('-computed_at', '-pk')
        .first()
    )
    tf_matrix = []
    if snap is not None and isinstance(snap.scan_payload, dict):
        payload = snap.scan_payload
        if radar_strategy == 'WATCHLIST':
            strategy = str(request_get.get('strategy') or '')
            timeframe = str(request_get.get('timeframe') or '')
            link = next((
                item for item in (payload.get('links') or [])
                if isinstance(item, dict)
                and str(item.get('strategy') or '') == strategy
                and str(item.get('timeframe') or '') == timeframe
            ), None)
            if link is not None:
                tf_matrix = link.get('tf_matrix') or []
        else:
            tf_matrix = payload.get('tf_matrix') or []
    return {
        'tf_matrix': tf_matrix,
        'pair': pair,
        'radar_tf': radar_tf,
        'radar_strategy': radar_strategy,
    }


def _snapshot_freshness_for_account(account, global_settings=None) -> tuple[float | None, bool]:
    """Return (age_minutes, is_stale) for the account's active RadarSnapshots without recomputation."""
    return RadarSnapshotService.account_freshness(account, global_settings=global_settings)


@login_required
def dashboard_view(request):
    """
    Главная панель квантового комбайна с аутентификацией и учетом профиля пользователя:
    - Проверка онбординга (инструктажа) при первом входе
    - Переключение режимов: Тестовый (Paper) / Живые деньги (Live)
    - Персональные и глобальные настройки ИИ
    """
    profile, _ = UserTradingProfile.objects.get_or_create(user=request.user)
    if not profile.has_completed_onboarding:
        return redirect('onboarding')

    global_settings = SystemGlobalSettings.get_settings()
    # 1. Загрузка аккаунтов бирж СТРОГО текущего пользователя
    accounts = ExchangeAccount.objects.filter(user=request.user).order_by('id')
    if not accounts.exists():
        ExchangeAccount.objects.create(user=request.user, name="Bybit Futures", exchange_id='bybit', balance_usdt=Decimal('5000.0'), is_testnet=True)
        ExchangeAccount.objects.create(user=request.user, name="Binance Futures", exchange_id='binance', balance_usdt=Decimal('5000.0'), is_testnet=True)
        accounts = ExchangeAccount.objects.filter(user=request.user).order_by('id')

    account_id = safe_int(request.POST.get('account_id') or request.GET.get('account_id'))
    account = accounts.filter(id=account_id).first() if account_id is not None else accounts.first()
    if account is None:
        # Чужой/несуществующий account_id не должен ломать страницу
        account = accounts.first()

    # Сборщик для текущей биржи
    collector = CryptoCollector(account.exchange_id, account)

    # 1.1 Список пар и выбранная монета — определяются ДО обработки POST,
    #     чтобы POST-обработчики (автопилот, Optuna) не падали на отсутствующей pair.
    pairs = TradingPair.objects.filter(exchange=account).order_by('symbol')
    if not pairs.exists():
        for sym in ["BTC/USDT:USDT", "ETH/USDT:USDT", "SOL/USDT:USDT", "DOGE/USDT:USDT"]:
            TradingPair.objects.get_or_create(
                symbol=sym,
                exchange=account,
                defaults={'base_asset': sym.split('/')[0], 'is_active': True}
            )
        pairs = TradingPair.objects.filter(exchange=account).order_by('symbol')

    selected_symbol = request.GET.get('symbol')
    pair = pairs.filter(symbol=selected_symbol).first() if selected_symbol else pairs.filter(is_active=True).first()
    if not pair:
        pair = pairs.first()

    # 2. Обработка POST-запросов
    if request.method == "POST":
        action = request.POST.get("action")

        # 2.0 Переключение тумблера Автопилота
        if action == "toggle_autopilot":
            profile.is_autopilot_enabled = not profile.is_autopilot_enabled
            profile.save()
            status = "ВКЛЮЧЕН" if profile.is_autopilot_enabled else "ОТКЛЮЧЕН"
            messages.warning(request, f"🤖 Режим АВТОПИЛОТА {status}!")
            return redirect(f"/overview/?account_id={account.id}&symbol={_pair_or_empty(pair)}")

        # 2.1 Закрытие позиции из Обзора
        elif action == "close_position":
            pos_id = safe_int(request.POST.get("position_id"))
            if pos_id is None:
                messages.error(request, "Некорректный идентификатор позиции.")
                return redirect(f"/overview/?account_id={account.id}")
            with transaction.atomic():
                pos = (
                    Position.objects.select_for_update()
                    .filter(id=pos_id, account=account, account__user=request.user, status='OPEN')
                    .select_related('pair', 'account')
                    .first()
                )
                if pos is None:
                    messages.warning(request, "Открытая позиция не найдена или уже закрыта.")
                    return redirect(f"/overview/?account_id={account.id}")
                try:
                    if pos.mode == 'MANUAL':
                        ExecutionEngine.close_manual_position(pos)
                    elif pos.mode == 'PAPER':
                        metric_px = DerivativesMetric.objects.filter(pair=pos.pair).order_by('-timestamp').first()
                        exit_px = (
                            metric_px.mark_price if (metric_px and metric_px.mark_price)
                            else (pos.current_price or pos.entry_price)
                        )
                        ExecutionEngine.finalize_close(
                            pos, exit_px, "Закрытие из обзора",
                            order_type='MARKET', apply_slippage=True,
                        )
                    elif pos.mode == 'LIVE':
                        ExecutionEngine._close_live_position(pos, "Закрытие из обзора")
                    else:
                        messages.error(request, f"Неизвестный режим позиции: {pos.mode}")
                        return redirect(f"/overview/?account_id={account.id}")
                    messages.success(request, f"Позиция {pos.side} {pos.pair.symbol} закрыта.")
                except Exception as exc:
                    messages.error(request, f"Не удалось закрыть позицию: {exc}")
            return redirect(f"/overview/?account_id={account.id}")

        # Подключение любой новой биржи из CCXT
        elif action == "add_exchange":
            raw_exchange = request.POST.get("acc_exchange_id", "").strip().lower()
            name = request.POST.get("acc_name", "").strip() or f"Биржа {raw_exchange.upper()}"
            api_key = request.POST.get("acc_api_key", "").strip()
            api_secret = request.POST.get("acc_api_secret", "").strip()
            api_password = request.POST.get("acc_api_password", "").strip()
            is_testnet = request.POST.get("acc_is_testnet") == "on"

            if raw_exchange not in ccxt.exchanges:
                messages.error(request, f"Биржа '{raw_exchange}' не найдена в каталоге CCXT. Выберите существующую из списка.")
                return redirect(f"/overview/?account_id={account.id}")

            new_acc = ExchangeAccount.objects.create(
                user=request.user,
                name=name,
                exchange_id=raw_exchange,
                api_key=api_key,
                api_secret=api_secret,
                api_password=api_password,
                is_testnet=is_testnet,
                balance_usdt=Decimal('5000.0') if not api_key else Decimal('0.0')
            )
            messages.success(request, f"🎉 Биржа {new_acc.name} ({new_acc.exchange_id.upper()}) успешно подключена!")
            return redirect(f"/overview/?account_id={new_acc.id}")

        # 2.2 Редактирование API-ключей
        elif action == "update_api_keys":
            update_exchange_credentials(
                account,
                api_key=request.POST.get("api_key", ""),
                api_secret=request.POST.get("api_secret", ""),
                api_password=request.POST.get("api_password", ""),
                is_testnet=request.POST.get("is_testnet") == "on",
                keep_existing_when_empty=True,
            )
            messages.success(request, f"🔐 API-ключи для биржи {account.name} сохранены!")
            return redirect(f"/overview/?account_id={account.id}")

        # 2.3 Удаление биржевого аккаунта
        elif action == "delete_exchange":
            del_id = safe_int(request.POST.get("account_id"))
            if del_id is not None and accounts.count() > 1:
                ExchangeAccount.objects.filter(id=del_id, user=request.user).delete()
                messages.info(request, "Биржевой аккаунт удален.")
            next_acc = ExchangeAccount.objects.filter(user=request.user).order_by('id').first()
            return redirect(f"/overview/?account_id={next_acc.id}" if next_acc else "/overview/")

        # 2.35 Проверка API подключённой биржи (только чтение)
        elif action == "check_exchange":
            check_id = safe_int(request.POST.get("account_id"))
            target = accounts.filter(id=check_id).first() if check_id is not None else None
            if not target:
                messages.error(request, "Аккаунт для проверки не найден.")
                return redirect(f"/overview/?account_id={account.id}")
            result = ExchangeHealth.check_api(target)
            level = messages.success if result['ok'] else messages.warning
            level(request, " · ".join(result['messages']))
            return redirect(f"/overview/?account_id={target.id}")

        # 2.4 Включение/отключение монеты (чекбокс)
        elif action == "toggle_coin":
            symbol = request.POST.get("symbol", "").strip().upper()
            enable = request.POST.get("enable") == "1"

            if symbol and not symbol.endswith(":USDT"):
                clean = symbol.replace('/USDT', '').replace('USDT', '')
                symbol = f"{clean}/USDT:USDT"

            try:
                p = collector.ensure_pair(symbol)
            except Exception as e:
                suggestions = []
                try:
                    base = symbol.split('/')[0]
                    suggestions = [m['symbol'] for m in collector.fetch_markets(search=base, limit=5)]
                except Exception:
                    pass
                hint = f" Похожие: {', '.join(suggestions)}" if suggestions else ""
                messages.error(request, f"{e}{hint}")
                return redirect(f"/overview/?account_id={account.id}")

            p.is_active = enable
            p.save(update_fields=['is_active'])

            if enable:
                try:
                    collector.fetch_and_save_derivatives(symbol, account)
                except Exception:
                    pass
                messages.success(
                    request,
                    f"Монета {symbol} включена в активную торговлю на {account.name} "
                    f"(min notional ${p.min_notional})."
                )
            else:
                RadarSnapshotService.invalidate(account=account, pair=p)
                messages.info(request, f"Монета {symbol} отключена от торговли.")
            return redirect(f"/overview/?account_id={account.id}&symbol={symbol}")

        # 2.5 Экстренная остановка (Kill Switch)
        elif action == "kill_switch":
            res = RiskManager.execute_kill_switch(account)
            carry_closed = res.get('closed_carry_positions', 0)
            errors = res.get('errors') or []
            message = (
                f"🚨 KILL SWITCH сработал! Закрыто позиций: {res['closed_positions']}, "
                f"carry-пар: {carry_closed}, отменено ордеров: {res['cancelled_orders']}."
            )
            if errors:
                message += f" Ошибок: {len(errors)} (см. журнал)."
            messages.error(request, message)
            return redirect(f"/overview/?account_id={account.id}")

        # 2.6 Принудительное обновление рынка
        elif action == "refresh_data":
            active_p = TradingPair.objects.filter(exchange=account, is_active=True)
            for p in active_p:
                try:
                    collector.fetch_and_save_derivatives(p.symbol, account)
                except Exception:
                    pass
            messages.success(request, f"🔄 Метрики по активным монетам биржи {account.name} обновлены!")
            return redirect(f"/overview/?account_id={account.id}")

        # 2.8 Запуск оптимизатора Optuna
        elif action == "run_optuna":
            if not request.user.is_staff:
                messages.error(request, "Запуск оптимизации Optuna доступен только администратору (staff).")
                return redirect(f"/overview/?account_id={account.id}")
            symbol = request.POST.get("symbol", "").strip() or _pair_or_empty(pair)
            if not symbol:
                messages.error(request, "Символ для оптимизации не определен.")
                return redirect(f"/overview/?account_id={account.id}")
            trials_val = safe_int(request.POST.get("trials", 20))
            trials = max(1, min(100, trials_val if trials_val is not None else 20))
            try:
                from apps.strategies.optimizer import StrategyOptimizer
                opt_res = StrategyOptimizer.optimize_thresholds(symbol, trials, account=account)
                if "error" in opt_res:
                    messages.error(request, f"Ошибка оптимизации: {opt_res['error']}")
                else:
                    best = opt_res['best_params']
                    messages.success(
                        request,
                        f"🎯 Optuna подобрала и ПРИМЕНИЛА параметры для {symbol}: "
                        f"Funding Threshold = {best['high_funding_threshold']:.6f}, "
                        f"Stop Loss = {best['stop_loss_pct']*100:.2f}%, "
                        f"Take Profit = {best['take_profit_pct']*100:.2f}%, "
                        f"сделок в симуляции: {opt_res.get('simulated_trades', 0)}"
                    )
            except Exception as oe:
                messages.error(request, f"Сбой Optuna: {oe}")
            return redirect(f"/overview/?account_id={account.id}&symbol={symbol}")

        # 2.9 Ручное подтверждение гибридного входа
        elif action in ("confirm_proposal", "reject_proposal"):
            proposal_id = safe_int(request.POST.get("proposal_id"))
            if proposal_id is None:
                messages.error(request, "Некорректный идентификатор заявки.")
                return redirect(f"/overview/?account_id={account.id}")
            with transaction.atomic():
                proposal = (
                    TradeProposal.objects
                    .select_for_update()
                    .select_related("account", "pair")
                    .filter(
                        id=proposal_id,
                        account__user=request.user,
                        status="PENDING",
                    )
                    .first()
                )
                if not proposal:
                    messages.error(request, "Proposal not found or already decided.")
                    return redirect(f"/overview/?account_id={account.id}")

                if proposal.is_expired:
                    proposal.status = "EXPIRED"
                    proposal.decided_at = timezone.now()
                    proposal.save(update_fields=["status", "decided_at"])
                    messages.warning(request, "Proposal expired before confirmation.")
                    return redirect(f"/overview/?account_id={proposal.account_id}")

                if action == "reject_proposal":
                    proposal.status = "REJECTED"
                    proposal.decided_at = timezone.now()
                    proposal.save(update_fields=["status", "decided_at"])
                    messages.info(request, "Proposal rejected.")
                    return redirect(f"/overview/?account_id={proposal.account_id}")

                if proposal.mode == 'MANUAL' and not manual_card_passes(proposal, global_settings, timezone.now()):
                    messages.warning(request, 'Карточка не прошла проверку. Доступно только наблюдение.')
                    return redirect(f"/overview/?account_id={proposal.account_id}")

                if proposal.mode == "LIVE":
                    if not global_settings.allow_live_trading:
                        proposal.status = "FAILED"
                        proposal.execution_error = "LIVE trading is disabled in global settings."
                        proposal.decided_at = timezone.now()
                        proposal.save(update_fields=["status", "execution_error", "decided_at"])
                        messages.error(request, "LIVE proposal refused: LIVE trading is disabled.")
                        return redirect(f"/overview/?account_id={proposal.account_id}")
                    gate = ResearchGate.evaluate(
                        proposal.pair, global_settings,
                        strategy=ResearchGate.strategy_for_mode(global_settings.strategy_mode),
                    )
                    if not gate.allowed:
                        proposal.status = "FAILED"
                        proposal.execution_error = f"ResearchGate: {gate.reason}"
                        proposal.decided_at = timezone.now()
                        proposal.save(update_fields=["status", "execution_error", "decided_at"])
                        messages.error(request, f"LIVE proposal refused by ResearchGate: {gate.reason}")
                        return redirect(f"/overview/?account_id={proposal.account_id}")

                try:
                    sig_meta = proposal.signal if isinstance(proposal.signal, dict) else {}
                    pos = ExecutionEngine.open_position(
                        account=proposal.account,
                        pair=proposal.pair,
                        side=proposal.side,
                        size_usd=proposal.size_usd,
                        entry_price=proposal.entry_price,
                        stop_loss_price=proposal.stop_loss_price,
                        take_profit_price=proposal.take_profit_price,
                        mode=proposal.mode,
                        trailing_step_r=sig_meta.get('step_r'),
                        strategy_name=str(sig_meta.get('strategy') or ''),
                        leverage=sig_meta.get('recommended_leverage') or 1,
                        require_reduce_only_stop=bool(sig_meta.get('require_reduce_only_stop', False)),
                    )
                    proposal.position = pos
                    proposal.status = "CONFIRMED"
                    proposal.decided_at = timezone.now()
                    proposal.save(update_fields=["status", "decided_at", "position"])
                    messages.success(request, "Proposal confirmed and executed through RiskGuard.")
                except Exception as exc:
                    proposal.status = "FAILED"
                    proposal.execution_error = str(exc)
                    proposal.decided_at = timezone.now()
                    proposal.save(update_fields=["status", "execution_error", "decided_at"])
                    messages.error(request, f"Proposal execution failed: {exc}")
                return redirect(f"/overview/?account_id={proposal.account_id}&symbol={proposal.pair.symbol}")

        elif action == "approve_hybrid":
            side = request.POST.get("side", "").strip().upper()
            symbol = request.POST.get("symbol")
            p = TradingPair.objects.filter(exchange=account, symbol=symbol).first()

            if side not in ('LONG', 'SHORT'):
                messages.error(request, f"Некорректное направление сделки: '{side}'. Ожидалось LONG или SHORT.")
                return redirect(f"/overview/?account_id={account.id}&symbol={_pair_or_empty(p)}")
            if p is None:
                messages.error(request, f"Пара {symbol} не найдена на бирже {account.name}.")
                return redirect(f"/overview/?account_id={account.id}")
            try:
                entry_price = Decimal(request.POST.get("entry_price"))
                stop_loss = Decimal(request.POST.get("stop_loss"))
            except (InvalidOperation, TypeError, ValueError):
                messages.error(request, "Некорректные значения цены входа или стоп-лосса.")
                return redirect(f"/overview/?account_id={account.id}&symbol={p.symbol}")
            if entry_price <= 0 or stop_loss <= 0:
                messages.error(request, "Цена входа и стоп-лосс должны быть положительными.")
                return redirect(f"/overview/?account_id={account.id}&symbol={p.symbol}")
            if side == 'LONG' and stop_loss >= entry_price:
                messages.error(request, "Для LONG стоп-лосс должен быть ниже цены входа.")
                return redirect(f"/overview/?account_id={account.id}&symbol={p.symbol}")
            if side == 'SHORT' and stop_loss <= entry_price:
                messages.error(request, "Для SHORT стоп-лосс должен быть выше цены входа.")
                return redirect(f"/overview/?account_id={account.id}&symbol={p.symbol}")
            try:
                size_usd = Decimal(request.POST.get("size_usd", "100.0"))
            except (InvalidOperation, TypeError, ValueError):
                messages.error(request, "Некорректный размер позиции.")
                return redirect(f"/overview/?account_id={account.id}&symbol={p.symbol}")
            if size_usd <= 0:
                messages.error(request, "Размер позиции должен быть положительным.")
                return redirect(f"/overview/?account_id={account.id}&symbol={p.symbol}")

            take_profit = None
            raw_tp = request.POST.get("take_profit", "").strip()
            if raw_tp:
                try:
                    take_profit = Decimal(raw_tp)
                except (InvalidOperation, TypeError, ValueError):
                    messages.error(request, "Некорректное значение тейк-профита.")
                    return redirect(f"/overview/?account_id={account.id}&symbol={p.symbol}")
                if take_profit <= 0:
                    messages.error(request, "Тейк-профит должен быть положительным.")
                    return redirect(f"/overview/?account_id={account.id}&symbol={p.symbol}")
                if side == 'LONG' and take_profit <= entry_price:
                    messages.error(request, "Для LONG тейк-профит должен быть выше цены входа.")
                    return redirect(f"/overview/?account_id={account.id}&symbol={p.symbol}")
                if side == 'SHORT' and take_profit >= entry_price:
                    messages.error(request, "Для SHORT тейк-профит должен быть ниже цены входа.")
                    return redirect(f"/overview/?account_id={account.id}&symbol={p.symbol}")

            mode = 'PAPER'
            if profile.trading_mode == 'LIVE' and global_settings.allow_live_trading and account.api_key:
                gate = ResearchGate.evaluate(
                    p, global_settings,
                    strategy=ResearchGate.strategy_for_mode(global_settings.strategy_mode),
                )
                if gate.allowed:
                    mode = 'LIVE'
                else:
                    messages.warning(
                        request,
                        f"LIVE заблокирован ResearchGate: {gate.reason} Сделка исполнена в PAPER."
                    )

            try:
                pos = ExecutionEngine.open_position(
                    account=account,
                    pair=p,
                    side=side,
                    size_usd=size_usd,
                    entry_price=entry_price,
                    stop_loss_price=stop_loss,
                    take_profit_price=take_profit,
                    mode=mode
                )
                messages.success(request, f"✅ Сделка {side} {symbol} на ${size_usd} исполнена в режиме [{mode}] со стопом ${stop_loss}!")
            except Exception as e:
                messages.error(request, f"Отказ Risk Manager: {e}")
            return redirect(f"/overview/?account_id={account.id}&symbol={_pair_or_empty(p)}")

    # Метрики по выбранной монете
    metric = None
    if pair:
        metric = DerivativesMetric.objects.filter(pair=pair).order_by('-timestamp').first()
        if not metric:
            try:
                metric = collector.fetch_and_save_derivatives(pair.symbol, account)
            except Exception:
                pass

    open_positions = Position.objects.filter(account=account, status='OPEN').order_by('-opened_at')
    carry_positions = CarryPosition.objects.filter(
        account=account, status='OPEN',
    ).select_related('pair').order_by('-opened_at')
    recent_orders = Order.objects.filter(position__account=account).order_by('-created_at')[:10]

    # Анализ стратегии и LLM (строго по текущей паре через общий резолвер)
    signal = {"action": "HOLD", "reason": "Нет пары"}
    verdict = None
    if pair:
        signal = evaluate_active_strategy(pair, account, global_settings)
        if signal.get('action') in ('LONG', 'SHORT'):
            verdict = LLMSanityChecker.evaluate_signal(signal)

    # Полный список всех 103+ поддерживаемых CCXT бирж
    all_exchanges = CryptoCollector.get_all_supported_exchanges()

    research_gate = ResearchGate.status_for_pair(
        pair,
        strategy=ResearchGate.strategy_for_mode(global_settings.strategy_mode),
    ) if pair else None
    data_quality = DataQualityChecker.check_pair(pair, '1h') if pair else None
    orchestrator_decision = None
    if pair:
        try:
            orchestrator_decision = Orchestrator.evaluate(
                account, pair,
                mode=global_settings.execution_mode,
                trade_mode=profile.trading_mode,
                persist=False,
            )
        except Exception as oe:
            logger.warning("Orchestrator dashboard evaluation failed: %s", oe)
    recent_events = ReconciliationEvent.objects.filter(
        account=account, resolved=False,
    ).order_by('-created_at')[:5]
    heartbeat = SystemHeartbeat.objects.filter(name='market_data_scheduler').first()
    radar_snapshot_age_minutes, radar_snapshots_stale = _snapshot_freshness_for_account(
        account, global_settings=global_settings,
    )

    context = {
        'nav_active': 'overview',
        'profile': profile,
        'effective_mode': profile.trading_mode,
        'global_settings': global_settings,
        'account': account,
        'accounts': accounts,
        'pair': pair,
        'pairs': pairs,
        'metric': metric,
        'open_positions': open_positions,
        'carry_positions': carry_positions,
        'recent_orders': recent_orders,
        'signal': signal,
        'verdict': verdict,
        'risk_policy': RiskManager.get_active_policy(),
        'all_exchanges': all_exchanges,
        'research_gate': research_gate,
        'data_quality': data_quality,
        'orchestrator_decision': orchestrator_decision,
        'pending_proposals': TradeProposal.objects.filter(
            account=account, account__user=request.user, status='PENDING',
            expires_at__gt=timezone.now(),
        ).select_related('pair').order_by('created_at'),
        'recent_events': recent_events,
        'heartbeat': heartbeat,
        'scheduler_external': RuntimeServiceManager.external_scheduler_active(),
        'scheduler_heartbeat_age': (
            round((timezone.now() - heartbeat.last_seen).total_seconds() / 60.0, 1)
            if heartbeat else None
        ),
        'radar_snapshot_age_minutes': radar_snapshot_age_minutes,
        'radar_snapshots_stale': radar_snapshots_stale,
        'latest_backtest': BacktestResult.objects.filter(pair=pair).order_by('-created_at').first() if pair else None,
        'exchange_health': [ExchangeHealth.summary(acc) for acc in accounts],
    }
    from apps.strategies.portfolio_paper import portfolio_kpis
    context['portfolio_kpis'] = portfolio_kpis(user=request.user)
    return render(request, 'dashboard.html', context)


@login_required
def api_markets_view(request):
    """Поиск реально торгуемых символов биржи для автодополнения."""
    accounts = ExchangeAccount.objects.filter(user=request.user).order_by('id')
    account_id = safe_int(request.GET.get('account_id'))
    account = accounts.filter(id=account_id).first() if account_id is not None else accounts.first()
    if not account:
        return JsonResponse({'ok': False, 'markets': [], 'error': 'Нет биржевого аккаунта'}, status=404)
    query = request.GET.get('q', '')
    try:
        collector = CryptoCollector(account.exchange_id, account)
        markets = collector.fetch_markets(search=query, limit=30)
        return JsonResponse({'ok': True, 'markets': markets, 'exchange': account.exchange_id})
    except Exception as e:
        return JsonResponse({'ok': False, 'markets': [], 'error': str(e)}, status=502)


@login_required
def carry_radar_view(request):
    """Carry Radar: статус возможностей из CarryEngine, обновление через LabJob."""
    accounts = ExchangeAccount.objects.filter(user=request.user).order_by('id')
    account_id = safe_int(request.POST.get('account_id') or request.GET.get('account_id'))
    account = accounts.filter(id=account_id).first() if account_id is not None else accounts.first()
    if account is None:
        account = accounts.first()

    settings = SystemGlobalSettings.get_settings()

    if request.method == 'POST' and request.POST.get('action') == 'refresh_carry':
        if account is None:
            return redirect('/carry/')
        job, reused = LabJobManager.enqueue_or_reuse(
            kind='carry_scan', account=account, params={},
            user_id=request.user.id,
        )
        suffix = ' (уже выполняется).' if reused else '.'
        messages.info(
            request,
            f"Обновление Carry Radar поставлено в очередь: задача {str(job.id)[:8]}{suffix}",
        )
        return redirect(f"/carry/?account_id={account.id}&job_id={job.id}")

    profile, _ = UserTradingProfile.objects.get_or_create(user=request.user)
    trade_mode = profile.trading_mode
    all_rows = CarryRadarService.rows(account, settings, trade_mode=trade_mode)
    actionable_count = sum(1 for r in all_rows if r['display_status'] == 'READY')
    candidate_count = sum(1 for r in all_rows if r['display_status'] == 'CANDIDATE')

    raw_status = (request.GET.get('carry_status') or 'all').strip()
    if raw_status.upper() in ('READY', 'CANDIDATE'):
        carry_status = raw_status.upper()
    else:
        carry_status = 'all'
    carry_q = (request.GET.get('carry_q') or '').strip()
    filtered_rows = all_rows
    if carry_status != 'all':
        filtered_rows = [r for r in filtered_rows if r.get('display_status') == carry_status]
    if carry_q:
        needle = carry_q.upper()
        filtered_rows = [
            r for r in filtered_rows if needle in str(r.get('pair') or '').upper()
        ]
    carry_total = len(all_rows)
    carry_filtered_total = len(filtered_rows)
    carry_pages = max(1, (carry_filtered_total + CARRY_PAGE_SIZE - 1) // CARRY_PAGE_SIZE)
    carry_page = safe_int(request.GET.get('carry_page')) or 1
    if carry_page < 1:
        carry_page = 1
    if carry_page > carry_pages:
        carry_page = carry_pages
    carry_start = (carry_page - 1) * CARRY_PAGE_SIZE
    page_rows = filtered_rows[carry_start:carry_start + CARRY_PAGE_SIZE]
    carry_has_prev = carry_page > 1
    carry_has_next = carry_page < carry_pages

    # Rows are computed live from DerivativesMetric by CarryEngine, so the
    # banner must use the freshest metric of this account's active pairs —
    # not a global CarrySnapshot that may be stale or belong to another user.
    if account is not None:
        carry_metrics = DerivativesMetric.objects.filter(
            pair__exchange=account, pair__is_active=True,
        )
    else:
        carry_metrics = DerivativesMetric.objects.none()
    data_as_of = _as_of_iso(carry_metrics.aggregate(Max('timestamp'))['timestamp__max'])
    context = {
        'nav_active': 'carry',
        'accounts': accounts,
        'account': account,
        'rows': page_rows,
        'kpi_row': all_rows[0] if all_rows else None,
        'rows_total': carry_total,
        'rows_filtered_total': carry_filtered_total,
        'carry_status': carry_status,
        'carry_q': carry_q,
        'carry_page': carry_page,
        'carry_pages': carry_pages,
        'carry_page_start': carry_start + 1 if page_rows else 0,
        'carry_page_end': carry_start + len(page_rows),
        'carry_has_prev': carry_has_prev,
        'carry_has_next': carry_has_next,
        'carry_prev_page': carry_page - 1 if carry_has_prev else None,
        'carry_next_page': carry_page + 1 if carry_has_next else None,
        'min_net_apr': float(settings.carry_min_net_apr_pct),
        'actionable_count': actionable_count,
        'candidate_count': candidate_count,
        'settings': settings,
        'trade_mode': trade_mode,
        'job_id': str(request.GET.get('job_id') or ''),
        'data_as_of': data_as_of,
        'freshness_warning': _freshness_warning(data_as_of),
    }
    return render(request, 'carry_radar.html', context)


@login_required
def research_view(request):
    """История walk-forward бэктестов и управление research gate."""
    accounts = ExchangeAccount.objects.filter(user=request.user).order_by('id')
    account_id = safe_int(request.POST.get('account_id') or request.GET.get('account_id'))
    account = accounts.filter(id=account_id).first() if account_id is not None else accounts.first()
    if account is None:
        account = accounts.first()
    pairs_qs = TradingPair.objects.filter(exchange=account).order_by('symbol') if account else TradingPair.objects.none()
    clean_pair_ids = [
        p.id for p in pairs_qs
        if '-' not in p.symbol and p.symbol.count('/') == 1
    ]
    pairs = pairs_qs.filter(id__in=clean_pair_ids) if clean_pair_ids else pairs_qs
    selected_symbol = request.POST.get('symbol') or request.GET.get('symbol')
    if selected_symbol == '__all__':
        # После пакетного запуска форма показывает «Все пары», но карточка
        # допуска и бэктест должны опираться на конкретную пару.
        gate_symbol = str(request.GET.get('gate_symbol') or '').strip()
        pair = pairs_qs.filter(symbol=gate_symbol).first() if gate_symbol else None
        if pair is None:
            pair = pairs.filter(is_active=True).first() or pairs.first()
    elif selected_symbol:
        pair = pairs_qs.filter(symbol=selected_symbol).first()
    else:
        latest_bt = (
            BacktestResult.objects.filter(pair__exchange=account, pair_id__in=clean_pair_ids)
            .select_related('pair')
            .order_by('-created_at')
            .first()
            if account else None
        )
        pair = (
            pairs.filter(is_active=True).first()
            or (latest_bt.pair if latest_bt else None)
            or pairs.first()
        )

    raw_lb = safe_int(request.POST.get('cs_lookback') or request.GET.get('cs_lookback'))
    cs_lookback = raw_lb if raw_lb in (7, 14, 21) else 14
    raw_tk = safe_int(request.POST.get('cs_top_k') or request.GET.get('cs_top_k'))
    cs_top_k = raw_tk if raw_tk in (3, 4, 5) else 3

    if request.method == 'POST' and request.POST.get('action') == 'run_backtest':
        ALL_TIMEFRAMES = ('1h', '4h', '12h', '1d')
        raw_symbol = str(request.POST.get('symbol') or '').strip()
        raw_timeframe = str(request.POST.get('timeframe') or '').strip()
        # «Все пары» / «Все таймфреймы» разворачиваются здесь: воркер по-прежнему
        # получает ровно одну пару и один таймфрейм на задачу.
        symbols = (
            [p.symbol for p in pairs]
            if raw_symbol == '__all__' else
            [raw_symbol or (pair.symbol if pair else '')]
        )
        timeframes = ALL_TIMEFRAMES if raw_timeframe == '__all__' else [raw_timeframe or '1h']
        jobs: list = []
        reused_any = False
        missing = []
        if account is None:
            messages.error(request, "Нет биржевого аккаунта.")
        else:
            try:
                raw_train = safe_int(request.POST.get('train_days') if request.POST.get('train_days') not in (None, '') else 90)
                raw_test = safe_int(request.POST.get('test_days') if request.POST.get('test_days') not in (None, '') else 30)
                raw_step = safe_int(request.POST.get('step_days') if request.POST.get('step_days') not in (None, '') else 30)
                if raw_train is None or raw_test is None or raw_step is None:
                    raise ValueError("Параметры train_days, test_days и step_days должны быть целыми числами.")
                for target_symbol in symbols:
                    target_pair = pairs.filter(symbol=target_symbol).first()
                    if target_pair is None:
                        missing.append(target_symbol)
                        continue
                    for target_tf in timeframes:
                        params = {
                            'symbol': target_symbol,
                            'strategy': request.POST.get('strategy', 'moderate_trend'),
                            'timeframe': target_tf,
                            'train_days': max(14, min(365, raw_train)),
                            'test_days': max(7, min(180, raw_test)),
                            'step_days': max(7, min(180, raw_step)),
                        }
                        job, reused = LabJobManager.enqueue_or_reuse(
                            kind='research_wf', account=account, pair=target_pair,
                            params=params, user_id=request.user.id,
                        )
                        jobs.append(job)
                        reused_any = reused_any or reused
                if missing:
                    messages.error(request, "Пара не найдена: " + ", ".join(missing[:5]))
                if jobs:
                    suffix = ' (часть уже выполняется).' if reused_any else '.'
                    if len(jobs) == 1:
                        messages.info(
                            request,
                            f"Walk-forward поставлен в очередь: задача {str(jobs[0].id)[:8]}{suffix} "
                            "Результат появится здесь автоматически.",
                        )
                    else:
                        messages.info(
                            request,
                            f"Пакетный запуск: поставлено задач {len(jobs)} "
                            f"({len(symbols)} пар × {len(timeframes)} таймфреймов){suffix} "
                            "Результаты появятся в списке ниже.",
                        )
            except Exception as e:
                messages.error(request, f"Ошибка постановки задачи: {e}")
        if account is None:
            return redirect('/research/')
        query = (
            f"account_id={account.id}&symbol={quote(raw_symbol or '__all__')}"
            f"&timeframe={quote(raw_timeframe or '4h')}"
            f"&cs_lookback={cs_lookback}&cs_top_k={cs_top_k}"
        )
        if jobs:
            query += '&batch=' + ','.join(str(j.id) for j in jobs[:60])
            if raw_symbol == '__all__':
                first_symbol = str((jobs[0].params_json or {}).get('symbol') or '')
                if first_symbol:
                    query += '&gate_symbol=' + quote(first_symbol)
        if len(jobs) == 1:
            query += f"&job_id={jobs[0].id}"
        return redirect(f"/research/?{query}")

    # Явный job_id переживает редирект и перезагрузку страницы; без него
    # показываем последнюю задачу по выбранной паре за последние сутки.
    job = None
    requested_job_id = str(request.GET.get('job_id') or '').strip()
    if requested_job_id:
        try:
            parsed_job_id = uuid.UUID(requested_job_id)
        except (ValueError, AttributeError, TypeError):
            parsed_job_id = None
        if parsed_job_id is not None:
            jobs = LabJob.objects.filter(
                id=parsed_job_id, kind='research_wf',
                created_by_id=request.user.id,
            )
            if account is not None:
                jobs = jobs.filter(account=account)
            job = jobs.first()
    elif pair is not None and account is not None:
        job = LabJob.objects.filter(
            kind='research_wf', created_by_id=request.user.id,
            account=account, pair=pair,
            started_at__gte=timezone.now() - timedelta(hours=24),
        ).order_by('-started_at').first()
    job_id = str(job.id) if job is not None else ''
    research_job = LabJobManager.serialize(job) if job is not None else None

    # Список задач пакетного запуска переживает редирект через параметр batch.
    batch_jobs = []
    batch_total = 0
    raw_batch = str(request.GET.get('batch') or '').strip()
    if raw_batch and account is not None:
        all_batch_ids = [x for x in raw_batch.split(',') if x]
        batch_total = len(all_batch_ids)
        batch_ids = all_batch_ids[:60]
        batch_qs = LabJob.objects.filter(
            id__in=batch_ids, kind='research_wf', created_by_id=request.user.id,
            account=account,
        ).order_by('started_at')
        batch_jobs = []
        for j in batch_qs:
            item = LabJobManager.serialize(j)
            item['params'] = j.params_json or {}
            batch_jobs.append(item)

    filter_symbol = str(request.GET.get('filter_symbol') or '').strip()
    filter_timeframe = str(request.GET.get('filter_timeframe') or '').strip()
    if filter_symbol == '__all__':
        filter_symbol = ''
    if filter_timeframe == '__all__':
        filter_timeframe = ''

    history_qs = BacktestResult.objects.select_related('pair')
    if account:
        history_qs = history_qs.filter(pair__exchange=account)
    if filter_symbol:
        history_qs = history_qs.filter(pair__symbol=filter_symbol)
    if filter_timeframe:
        history_qs = history_qs.filter(timeframe=filter_timeframe)
    results_qs = history_qs.order_by('-created_at')[:50]

    # Real outcomes are keyed by the strategy stored in each proposal's signal.
    # Studio signals use the config id, with `studio_active` as a fallback alias.
    proposals_qs = TradeProposal.objects.all()
    if account:
        proposals_qs = proposals_qs.filter(account=account)
    outcome_summary = SignalOutcomeEvaluator.summarize(
        proposals_qs.order_by('-created_at')[:500]
    )
    by_strategy = outcome_summary.get('by_strategy', {})

    now = timezone.now()
    global_settings = SystemGlobalSettings.get_settings()
    results = []
    for br in results_qs:
        params = br.params if isinstance(br.params, dict) else {}
        data_end = br.data_end
        age_days = (
            max(0, round((now - data_end).total_seconds() / 86400.0, 1))
            if data_end is not None else None
        )
        studio_config_id = str(params.get('studio_config_id') or '').strip()
        if br.strategy == 'studio_rules' or studio_config_id or params.get('config_hash'):
            real_outcome = (
                by_strategy.get(studio_config_id) or by_strategy.get('studio_active')
            )
        else:
            real_outcome = by_strategy.get(br.strategy)
        dsr = effective_dsr(br)
        decision = ResearchGate.evaluate_result(br, global_settings, now=now)
        results.append({
            'created_at': br.created_at,
            'pair': br.pair,
            'strategy': br.strategy,
            'timeframe': br.timeframe,
            'oos_trades': br.oos_trades,
            'oos_net_return_pct': br.oos_net_return_pct,
            'oos_max_drawdown_pct': br.oos_max_drawdown_pct,
            'deflated_sharpe': dsr,
            'status': br.status,
            'engine_version': br.engine_version,
            'data_end': data_end,
            'age_days': age_days,
            'approved_for_live': bool(decision.allowed),
            'real_outcome': real_outcome,
        })

    try:
        from apps.strategies.cross_sectional import CrossSectionalMomentumEngine
        cs_ranking = CrossSectionalMomentumEngine.get_live_ranking(
            lookback_bars=cs_lookback, top_k=cs_top_k, timeframe='1d',
        )
        if not isinstance(cs_ranking, dict):
            cs_ranking = {'available': False}
    except Exception:
        cs_ranking = {'available': False}
    cs_ranking['as_of'] = cs_ranking.get('as_of')
    cs_ranking['stale'] = bool(
        _freshness_warning(_as_of_iso(cs_ranking['as_of']), now=now)
    )

    # Same account scope as the history table above: a foreign account's
    # newer result must not make an old local history look fresh.
    data_as_of = _as_of_iso(
        history_qs.aggregate(Max('created_at'))['created_at__max']
    )
    context = {
        'nav_active': 'research',
        'accounts': accounts,
        'account': account,
        'pairs': pairs,
        'pair': pair,
        'results': results,
        'cs_ranking': cs_ranking,
        'cs_lookback': cs_lookback,
        'cs_top_k': cs_top_k,
        'data_as_of': data_as_of,
        'freshness_warning': _freshness_warning(data_as_of),
        'job_id': job_id,
        'research_job': research_job,
        'batch_jobs': batch_jobs,
        'batch_total': batch_total,
        'filter_symbol': filter_symbol,
        'filter_timeframe': filter_timeframe,
        'all_timeframes': ('1h', '4h', '12h', '1d'),
        'settings': global_settings,
        'gate': ResearchGate.status_for_pair(
            pair,
            strategy=ResearchGate.strategy_for_mode(global_settings.strategy_mode),
        ) if pair else None,
    }
    return render(request, 'research.html', context)


STRATEGY_HUMAN_META: dict[str, tuple[str, str]] = {
    'mean_reversion': (
        'Возврат к среднему (флэт)',
        'Торговля в боковике: цена сильно отклонилась от средней — ожидаем откат обратно.',
    ),
    'trend_breakout': (
        'Пробой канала по тренду',
        'Выход цены за границу диапазона по направлению основного тренда.',
    ),
    'volatility_squeeze': (
        'Пробой сжатия волатильности',
        'Импульсный выход цены из узкой консолидации с подтверждением объёмом.',
    ),
    'triple_supertrend': (
        'Тройной SuperTrend',
        'Разворот по 3 индикаторам тренда со ступенчатым переносом стопа в безубыток.',
    ),
    'moderate_trend': (
        'Умеренный тренд',
        'Вход на откате внутри устойчивого тренда по EMA и RSI.',
    ),
    'funding_squeeze': (
        'Сквиз по фандингу и OI',
        'Перекос ставок финансирования и открытого интереса в одну сторону.',
    ),
}


def _fmt_price_plain(val) -> str:
    """Format price without trailing zeros or locale comma for human display and inputs."""
    if val is None or val == '':
        return ''
    try:
        num = float(val)
    except (TypeError, ValueError):
        return str(val)
    if num <= 0:
        return '0'
    if num >= 1000:
        return f"{num:.2f}"
    if num >= 1:
        text = f"{num:.4f}".rstrip('0').rstrip('.')
        return text if '.' in text or len(text) > 0 else f"{num:.2f}"
    return f"{num:.6f}".rstrip('0').rstrip('.')


def _fmt_price(val) -> str:
    plain = _fmt_price_plain(val)
    if not plain:
        return '—'
    try:
        num = float(plain)
        if num >= 1000:
            return f"${num:,.2f}"
    except (TypeError, ValueError):
        pass
    return f"${plain}"


def _fmt_usd(val) -> str:
    if val is None or val == '':
        return '—'
    try:
        return f"${float(val):,.2f}"
    except (TypeError, ValueError):
        return f"${val}"


def _fmt_qty(val) -> str:
    if val is None or val == '':
        return '0'
    try:
        num = float(val)
    except (TypeError, ValueError):
        return str(val)
    if num <= 0:
        return '0'
    if num >= 100:
        return f"{num:.2f}".rstrip('0').rstrip('.')
    if num >= 1:
        return f"{num:.4f}".rstrip('0').rstrip('.')
    return f"{num:.6f}".rstrip('0').rstrip('.')


def _display_symbol(symbol: str) -> tuple[str, bool]:
    sym = str(symbol or '')
    if sym.endswith(':USDT'):
        return sym[:-5], True
    return sym, False


def _tz_short_label() -> str:
    tz = str(getattr(django_settings, 'TIME_ZONE', 'UTC') or 'UTC')
    if tz == 'Europe/Moscow':
        return 'МСК'
    return tz


def _format_age_ru(dt) -> str:
    if not dt:
        return ''
    try:
        secs = max(0, int((timezone.now() - dt).total_seconds()))
    except Exception:
        return ''
    if secs < 90:
        return 'только что'
    mins = secs // 60
    if mins < 60:
        return f'{mins} мин назад'
    hours = mins // 60
    if hours < 24:
        return f'{hours} ч назад'
    days = hours // 24
    return f'{days} дн назад'


def _format_remaining_ru(expires_at) -> str:
    if not expires_at:
        return ''
    try:
        secs = int((expires_at - timezone.now()).total_seconds())
    except Exception:
        return ''
    if secs <= 0:
        return 'срок истёк'
    mins = max(1, secs // 60)
    hours, rem_mins = divmod(mins, 60)
    if hours > 0:
        return f'осталось {hours} ч {rem_mins:02d} мин'
    return f'осталось {mins} мин'


_OUTCOME_DISPLAY_MAP = {
    'TP_HIT': ('ds-badge-long', 'TP достигнут'),
    'TRAILING_PROFIT': ('ds-badge-long', 'Трейлинг в плюс'),
    'TIME_EXIT_WIN': ('ds-badge-long', 'Плюс по горизонту'),
    'SL_HIT': ('ds-badge-short', 'Стоп-лосс'),
    'TIME_EXIT_LOSS': ('ds-badge-short', 'Минус по горизонту'),
    'BREAKEVEN': ('ds-badge-muted', 'Безубыток'),
    'NOT_FILLED': ('ds-badge-muted', 'Сигнал не сработал'),
    'NO_DATA': ('ds-badge-warn', 'Нет данных для оценки'),
    'TRACKING': ('ds-badge-info', 'Ожидает входа'),
    'LIVE_POSITION': ('ds-badge-info', 'В работе (позиция)'),
}

_OUTCOME_MODE_LABELS = {
    'ACTUAL': 'Факт (сделка)',
    'SIMULATED': 'Симуляция (свечи)',
}

_OUTCOME_FAILURE_LABELS = {
    'GAP': 'Разрыв цены, вход отменён',
    'PRICE_NOT_REACHED': 'Цена не дошла до уровня',
    'INVALID_RISK': 'Некорректные параметры риска',
    'EXEC_ERROR': 'Ошибка исполнения',
    'DUPLICATE': 'Дубль карточки',
}

_OUTCOME_ENTRY_TYPE_LABELS = {
    'MARKET': 'рынок',
    'LIMIT': 'лимит',
}

_OUTCOME_LABEL_HINT = (
    'В Win Rate входят только сигналы с финальным исходом (прибыль, убыток или безубыток). '
    'Ожидающие входа и несостоявшиеся сигналы, а также сигналы без данных для оценки, '
    'не учитываются.'
)

_AI_VERDICT_LABELS = {
    'APPROVE': 'входи',
    'REJECT': 'не входи',
    'UNAVAILABLE': 'нет ответа',
}


def _ai_verdict_row(verdict) -> dict:
    """Вердикт для колонки ИИ: код остаётся хранимым значением, на экран идёт метка.

    `title` собирается из непустых частей: пустая причина не должна оставлять
    разделитель в начале подсказки.
    """
    decision = str(verdict.decision or '').strip().upper()
    parts = []
    reasoning = (verdict.reasoning or '').strip()
    if reasoning:
        parts.append(reasoning)
    if verdict.confidence is not None:
        parts.append(f'Уверенность: {round(verdict.confidence * 100)}%')
    error = (verdict.error or '').strip()
    if decision == 'UNAVAILABLE' and error:
        parts.append(error)
    return {
        'state': decision.lower(),
        # Неизвестный код не должен давать пустую цветную пилюлю: лучше
        # честное «неизвестно», чем бейдж без текста.
        'label': _AI_VERDICT_LABELS.get(decision) or 'неизвестно',
        'reasoning': verdict.reasoning or '',
        'confidence': verdict.confidence,
        'title': ' · '.join(parts),
    }


def _format_outcome_fields(proposal: TradeProposal) -> dict:
    """Format persisted TradeProposal outcome metrics into UI-ready Russian labels and numeric flags."""
    st = str(getattr(proposal, 'outcome_status', '') or '')
    mode = str(getattr(proposal, 'outcome_mode', '') or '')
    default_label = 'Не оценивался' if proposal.status == 'FAILED' else 'Ожидает оценки'
    badge_cls, label = _OUTCOME_DISPLAY_MAP.get(st, ('ds-badge-muted', default_label))
    failure_reason = str(getattr(proposal, 'outcome_failure_reason', '') or '')
    if st == 'NOT_FILLED' and failure_reason in _OUTCOME_FAILURE_LABELS:
        label = _OUTCOME_FAILURE_LABELS[failure_reason]
    mode_label = _OUTCOME_MODE_LABELS.get(mode, '')

    raw_pnl = getattr(proposal, 'outcome_pnl_usd', None)
    pnl_num = round(float(raw_pnl), 2) if raw_pnl is not None else None
    if st == 'TRACKING' and pnl_num is not None:
        # TRACKING покрывает два разных состояния: вход ещё не случился и
        # вход случился, но сделка не закрыта по горизонту. Второе нельзя
        # подписывать «Ожидает входа» — рядом уже стоит посчитанный PnL.
        badge_cls, label = 'ds-badge-info', 'В симуляции'
    raw_r = getattr(proposal, 'outcome_r', None)
    r_val = float(raw_r) if raw_r is not None else None

    if pnl_num is not None and st not in ('NOT_FILLED', 'NO_DATA', ''):
        sign = '+' if pnl_num > 0 else ('-' if pnl_num < 0 else '')
        pnl_fmt = f"{sign}${abs(pnl_num):,.2f}"
    else:
        pnl_fmt = ''

    if r_val is not None and st not in ('NOT_FILLED', 'NO_DATA', ''):
        sign = '+' if r_val > 0 else ''
        r_fmt = f"{sign}{r_val:.2f}R"
    else:
        r_fmt = ''

    mfe = getattr(proposal, 'outcome_mfe_r', None)
    mae = getattr(proposal, 'outcome_mae_r', None)
    bars = int(getattr(proposal, 'outcome_bars_checked', 0) or 0)
    if mfe is not None or mae is not None:
        mfe_f = float(mfe) if mfe is not None else None
        mfe_str = f"{'+' if mfe_f > 0 else ''}{mfe_f:.2f}R" if mfe_f is not None else '—'
        mae_str = f"{float(mae):.2f}R" if mae is not None else '—'
        bars_str = f" · {bars} баров" if bars > 0 else ''
        mfe_mae_hint = f"Макс. ход {mfe_str} / просадка {mae_str}{bars_str}"
    else:
        mfe_mae_hint = ''

    if st in FINAL_OUTCOME_STATUSES and st != 'BREAKEVEN':
        if pnl_num is not None:
            is_win = pnl_num > 0
            is_loss = pnl_num <= 0
        else:
            is_win = st in ('TP_HIT', 'TRAILING_PROFIT', 'TIME_EXIT_WIN')
            is_loss = st in ('SL_HIT', 'TIME_EXIT_LOSS')
    else:
        is_win = False
        is_loss = False

    return {
        'outcome_status': st,
        'outcome_badge_cls': badge_cls,
        'outcome_label': label,
        'outcome_mode_label': mode_label,
        'outcome_pnl_fmt': pnl_fmt,
        'outcome_r_fmt': r_fmt,
        'outcome_mfe_mae_hint': mfe_mae_hint,
        'outcome_pnl_num': pnl_num,
        'outcome_is_win': is_win,
        'outcome_is_loss': is_loss,
    }


def _annotate_proposal(
    proposal: TradeProposal,
    analog_plain: str = '',
    account=None,
    risk_policy=None,
    current_price=None,
    price_updated_at=None,
) -> dict:
    sig = proposal.signal if isinstance(proposal.signal, dict) else {}
    entry = float(proposal.entry_price)
    stop = float(proposal.stop_loss_price)
    tp = float(proposal.take_profit_price) if proposal.take_profit_price else 0.0
    strategy_key = str(sig.get('strategy') or 'triple_supertrend')
    tf = str(sig.get('timeframe') or '4h')

    raw_step_r = sig.get('step_r')
    has_explicit_no_ladder = (
        ('trailing_ladder' in sig and not sig.get('trailing_ladder') and raw_step_r is None)
        or strategy_key == 'mean_reversion'
    )
    if has_explicit_no_ladder:
        step_r = None
        ladder = []
    else:
        step_r = float(raw_step_r or 1.0)
        ladder = sig.get('trailing_ladder') or build_trailing_ladder(
            proposal.side, entry, stop, step_r=step_r,
        )

    stop_pct = sig.get('stop_pct')
    if stop_pct is None and entry > 0:
        stop_pct = round(abs(entry - stop) / entry * 100.0, 2)
    tp_pct = round(abs(tp - entry) / entry * 100.0, 2) if tp > 0 and entry > 0 else None
    rr_ratio = round(tp_pct / float(stop_pct), 2) if stop_pct and tp_pct and float(stop_pct) > 0 else None

    qty = sig.get('qty')
    if not qty and entry > 0 and proposal.size_usd > 0:
        qty = str((proposal.size_usd / proposal.entry_price).quantize(Decimal('0.000001')))
    size_usd_f = float(proposal.size_usd or 0)
    risk_usd = round(size_usd_f * abs(entry - stop) / entry, 2) if entry > 0 and stop > 0 and size_usd_f > 0 else 0.0
    reward_usd = round(size_usd_f * abs(tp - entry) / entry, 2) if entry > 0 and tp > 0 and size_usd_f > 0 else 0.0

    raw_sym = proposal.pair.symbol if proposal.pair else ''
    display_symbol, is_futures = _display_symbol(raw_sym)
    base_asset = (getattr(proposal.pair, 'base_asset', '') or display_symbol.split('/')[0]).strip()

    meta_title, meta_hint = STRATEGY_HUMAN_META.get(
        strategy_key,
        (sig.get('strategy_label') or strategy_key, 'Торговый сетап активной стратегии.'),
    )
    if sig.get('strategy_label') and strategy_key.startswith('custom:'):
        meta_title = str(sig['strategy_label'])

    tf_labels = {'15m': '15м', '1h': '1ч', '4h': '4ч', '12h': '12ч', '1d': '1д (24ч)'}
    tf_label = tf_labels.get(tf, tf)

    leverage_hint = ''
    acc_obj = account or getattr(proposal, 'account', None)
    if acc_obj and float(getattr(acc_obj, 'balance_usdt', 0) or 0) > 0 and size_usd_f > 0:
        bal = float(acc_obj.balance_usdt)
        ratio = size_usd_f / bal
        max_lev = int(getattr(risk_policy, 'max_leverage', 3) or 3)
        margin_usd = size_usd_f / max(1, max_lev)
        if ratio <= 1.0:
            leverage_hint = f"{ratio * 100:.0f}% от депозита (маржа при {max_lev}× ≈ {_fmt_usd(margin_usd)})"
        else:
            leverage_hint = f"~{ratio:.1f}× к депозиту (маржа при {max_lev}× ≈ {_fmt_usd(margin_usd)})"

    rec_leverage = sig.get('recommended_leverage') if isinstance(sig, dict) else None
    if rec_leverage:
        leverage_hint += f" · Плечо: {int(rec_leverage)}x"
        reason = str(sig.get('leverage_reason') or '').strip()
        if reason:
            leverage_hint += f" ({reason})"

    created_local = timezone.localtime(proposal.created_at).strftime('%d.%m %H:%M') if proposal.created_at else ''
    expires_local = timezone.localtime(proposal.expires_at).strftime('%d.%m %H:%M') if proposal.expires_at else ''
    tz_label = _tz_short_label()
    expires_in_label = _format_remaining_ru(proposal.expires_at)

    cur_price_fmt = ''
    entry_diff_label = ''
    entry_diff_tone = 'muted'
    price_age_label = _format_age_ru(price_updated_at)
    if current_price is not None:
        try:
            cur_f = float(current_price)
        except (TypeError, ValueError):
            cur_f = 0.0
        if cur_f > 0 and entry > 0:
            cur_price_fmt = _fmt_price(cur_f)
            diff_pct = (cur_f - entry) / entry * 100.0
            if abs(diff_pct) < 0.1:
                entry_diff_label = 'рядом с входом'
                entry_diff_tone = 'good'
            elif proposal.side == 'LONG':
                if diff_pct < 0:
                    entry_diff_label = f"ниже входа на {abs(diff_pct):.2f}% (выгоднее)"
                    entry_diff_tone = 'good'
                elif diff_pct <= 1.2:
                    entry_diff_label = f"выше входа на +{diff_pct:.2f}%"
                    entry_diff_tone = 'muted'
                else:
                    entry_diff_label = f"ушла вверх на +{diff_pct:.2f}%"
                    entry_diff_tone = 'warn'
            else:
                if diff_pct > 0:
                    entry_diff_label = f"выше входа на +{diff_pct:.2f}% (выгоднее)"
                    entry_diff_tone = 'good'
                elif abs(diff_pct) <= 1.2:
                    entry_diff_label = f"ниже входа на {diff_pct:.2f}%"
                    entry_diff_tone = 'muted'
                else:
                    entry_diff_label = f"ушла вниз на {diff_pct:.2f}%"
                    entry_diff_tone = 'warn'

    arbiter = sig.get('arbiter') if isinstance(sig.get('arbiter'), dict) else {}
    stop_pct_val = round(float(stop_pct), 2) if stop_pct is not None else 0.0
    rr_ratio_val = round(float(rr_ratio), 2) if rr_ratio is not None else 0.0
    size_usd_val = round(size_usd_f, 2)
    risk_usd_val = float(risk_usd)
    reward_usd_val = float(reward_usd)
    created_ts = int(proposal.created_at.timestamp() * 1000) if proposal.created_at else 0

    sizing_formula_hint = ''
    if risk_usd > 0 and stop_pct_val > 0 and size_usd_f > 0:
        sizing_formula_hint = (
            f"Расчёт лота: допустимый убыток {_fmt_usd(risk_usd)} "
            f"÷ стоп {stop_pct_val:.2f}% = размер {_fmt_usd(size_usd_f)}"
        )
        if arbiter.get('verdict') == 'REDUCE_50':
            sizing_formula_hint += " · фильтр ×0.5"

    return {
        'obj': proposal,
        'strategy': strategy_key,
        'strategy_title': meta_title,
        'strategy_hint': meta_hint,
        'timeframe': tf,
        'timeframe_label': tf_label,
        'display_symbol': display_symbol,
        'is_futures': is_futures,
        'base_asset': base_asset,
        'side_human': 'покупка на рост' if proposal.side == 'LONG' else 'продажа на падение',
        'step_r': step_r,
        'stop_pct': stop_pct,
        'tp_pct': tp_pct,
        'rr_ratio': rr_ratio,
        'size_usd_val': size_usd_val,
        'risk_usd_val': risk_usd_val,
        'reward_usd_val': reward_usd_val,
        'rr_ratio_val': rr_ratio_val,
        'stop_pct_val': stop_pct_val,
        'created_ts': created_ts,
        'sizing_formula_hint': sizing_formula_hint,
        'entry_fmt': _fmt_price(entry),
        'current_price_fmt': cur_price_fmt,
        'entry_diff_label': entry_diff_label,
        'entry_diff_tone': entry_diff_tone,
        'price_age_label': price_age_label,
        'stop_fmt': _fmt_price(stop),
        'tp_fmt': _fmt_price(tp) if tp > 0 else '',
        'entry_input': _fmt_price_plain(entry),
        'stop_input': _fmt_price_plain(stop),
        'size_input': f"{size_usd_f:.2f}" if size_usd_f > 0 else '',
        'size_usd_fmt': _fmt_usd(size_usd_f),
        'risk_usd_fmt': _fmt_usd(risk_usd),
        'reward_usd_fmt': _fmt_usd(reward_usd) if reward_usd > 0 else '',
        'leverage_hint': leverage_hint,
        'qty': qty or '0',
        'qty_fmt': _fmt_qty(qty),
        'created_display': created_local,
        'expires_display': expires_local,
        'expires_in_label': expires_in_label,
        'tz_label': tz_label,
        'ladder': ladder,
        'influencer_summary': sig.get('influencer_summary') or '',
        'influencer_bias': sig.get('influencer_bias') or '',
        'arbiter': arbiter,
        'arbiter_verdict': arbiter.get('verdict') or '',
        'arbiter_label': arbiter.get('label') or '',
        'arbiter_reasons': list(arbiter.get('reasons') or []),
        'analog_plain': analog_plain,
        **_format_outcome_fields(proposal),
    }


def _annotate_manual_position(pos: Position) -> dict:
    entry = float(pos.entry_price)
    cur = float(pos.current_price or pos.entry_price)
    init_stop = float(pos.initial_stop_price or pos.stop_loss_price or 0)
    cur_stop = float(pos.stop_loss_price or 0)
    step_r = float(pos.trailing_step_r or 1.0)
    risk = abs(entry - init_stop) if init_stop > 0 else 0.0

    r_multiple = 0.0
    if risk > 0:
        r_multiple = ((cur - entry) / risk) if pos.side == 'LONG' else ((entry - cur) / risk)

    ladder = build_trailing_ladder(pos.side, entry, init_stop, step_r=step_r) if risk > 0 else []
    next_step = None
    for st in ladder:
        if r_multiple < st['trigger_r']:
            next_step = st
            break

    stop_status = 'Начальный'
    if init_stop > 0 and cur_stop > 0:
        if pos.side == 'LONG':
            if cur_stop > entry:
                stop_status = f"В плюсе (+{(cur_stop - entry) / risk:.1f}R)" if risk > 0 else "В плюсе"
            elif cur_stop >= entry:
                stop_status = "Безубыток (БУ)"
        else:
            if cur_stop < entry:
                stop_status = f"В плюсе (+{(entry - cur_stop) / risk:.1f}R)" if risk > 0 else "В плюсе"
            elif cur_stop <= entry:
                stop_status = "Безубыток (БУ)"

    notional_usd = (Decimal(str(pos.size)) * Decimal(str(pos.entry_price))).quantize(Decimal('0.01'))
    display_symbol, _ = _display_symbol(pos.pair.symbol if pos.pair else '')
    return {
        'obj': pos,
        'display_symbol': display_symbol,
        'entry_fmt': _fmt_price(entry),
        'cur_fmt': _fmt_price(cur),
        'stop_fmt': _fmt_price(cur_stop),
        'notional_usd': notional_usd,
        'notional_usd_fmt': _fmt_usd(notional_usd),
        'pnl_fmt': _fmt_usd(pos.unrealized_pnl),
        'r_multiple': round(r_multiple, 2),
        'step_r': step_r,
        'ladder': ladder,
        'next_step': next_step,
        'stop_status': stop_status,
        'initial_stop': pos.initial_stop_price or pos.stop_loss_price,
    }


_ANALOG_PLAIN_CACHE: dict[tuple, tuple[float, str]] = {}
_ANALOG_PLAIN_TTL_SEC = 600.0


def _analog_plain_cached(pair) -> str:
    import time as _time
    from apps.decision.macro_analogs import MacroAnalogService
    from apps.market_data.models import Candle, MacroSeriesPoint

    pair_id = getattr(pair, 'id', None)
    if pair_id is None:
        return ''
    latest_macro_id = MacroSeriesPoint.objects.order_by('-id').values_list('id', flat=True).first() or 0
    candle_cnt = Candle.objects.filter(pair_id=pair_id).count()
    key = (pair_id, latest_macro_id, candle_cnt)
    now_mono = _time.monotonic()
    hit = _ANALOG_PLAIN_CACHE.get(key)
    if hit and (now_mono - hit[0]) < _ANALOG_PLAIN_TTL_SEC:
        return hit[1]
    try:
        res = MacroAnalogService.find_similar_regimes(pair, include_rag_context=False)
    except Exception:
        return ''
    if not res.get('available'):
        text = ''
    else:
        h7 = ((res.get('horizons') or {}).get(7)) or ((res.get('horizons') or {}).get('7')) or {}
        if not h7:
            text = ''
        else:
            med = h7.get('median_return_pct', 0)
            wr = h7.get('win_rate_pct', 0)
            mae = h7.get('median_mae_pct', 0)
            med_str = f"+{med}%" if med > 0 else f"{med}%"
            text = (
                f"Похожие макро-недели ({res.get('sample_size', 0)} шт.): на горизонте 7 дней спот-цена монеты "
                f"в среднем менялась на {med_str} (росла в {wr}% случаев, типичная просадка {mae}%)."
            )
    if len(_ANALOG_PLAIN_CACHE) > 64:
        _ANALOG_PLAIN_CACHE.clear()
    _ANALOG_PLAIN_CACHE[key] = (now_mono, text)
    return text


def _fresh_radar(account, now):
    return RadarSnapshot.objects.filter(
        account=account, pair__exchange=account, pair__is_active=True,
        computed_at__gt=now - timedelta(minutes=RadarSnapshotService.STALE_AFTER_MINUTES),
    )


def _review_version(account, now):
    radar = _fresh_radar(account, now).aggregate(last=Max('computed_at'), count=Count('pk'))
    latest = SignalValidation.objects.filter(pair__exchange=account).aggregate(last=Max('pk'))
    return f"{radar['last']}:{radar['count']}:{latest['last']}"


@login_required
def signals_desk_view(request):
    """
    Пульт ручных сигналов (без API-ключей биржи):
    - работает на публичных свечах 4h + публичных ценах;
    - формирует готовые карточки сигналов Triple SuperTrend 4h с риск-сайзингом и лесенкой стопов;
    - сопровождает открытые ручные позиции (MANUAL) со ступенчатым трейлингом и алертами в Telegram;
    - показывает свежий контекст роликов @crypto_frontman.
    """
    from apps.market_data.move_tracker import panel
    from apps.market_data.study_bars import SYMBOLS
    if request.GET.get('fragment') == 'moves' and request.method == 'GET':
        selected = ExchangeAccount.objects.filter(user=request.user, pk=safe_int(request.GET.get('account_id'))).first()
        if not selected:
            return JsonResponse({'ok': False}, status=404)
        return render(request, 'market_moves.html', {'moves': panel(selected)})
    if request.GET.get('fragment') == 'scan-details' and request.method == 'GET':
        selected = ExchangeAccount.objects.filter(
            user=request.user, pk=safe_int(request.GET.get('account_id')),
        ).first()
        pair = TradingPair.objects.filter(
            exchange=selected, pk=safe_int(request.GET.get('pair_id')), is_active=True,
        ).first() if selected else None
        if not selected or pair is None:
            return JsonResponse({'ok': False}, status=404)
        return render(
            request,
            'signals_scan_details.html',
            _scan_details_fragment_context(selected, pair, request.GET),
        )
    global_settings = SystemGlobalSettings.get_settings()
    risk_policy = RiskManager.get_active_policy()

    accounts = ExchangeAccount.objects.filter(user=request.user).order_by('id')
    if not accounts.exists():
        ExchangeAccount.objects.create(
            user=request.user, name="Bybit Futures (Сигналы)",
            exchange_id='bybit', balance_usdt=Decimal('1000.0'), is_testnet=False,
        )
        accounts = ExchangeAccount.objects.filter(user=request.user).order_by('id')

    account_id = safe_int(request.POST.get('account_id') or request.GET.get('account_id'))
    account = accounts.filter(id=account_id).first() if account_id is not None else accounts.first()
    if account is None:
        account = accounts.first()

    pairs = TradingPair.objects.filter(exchange=account, is_active=True).order_by('symbol')
    if not pairs.exists():
        for default_sym in ('BTC/USDT:USDT', 'ETH/USDT:USDT'):
            TradingPair.objects.get_or_create(
                exchange=account, symbol=default_sym,
                defaults={'base_asset': default_sym.split('/')[0], 'quote_asset': 'USDT', 'is_active': True},
            )
        pairs = TradingPair.objects.filter(exchange=account, is_active=True).order_by('symbol')

    raw_radar_tf = (
        request.POST.get('radar_tf') or request.POST.get('scan_timeframe')
        or request.GET.get('radar_tf') or 'ALL'
    ).strip()
    radar_tf = raw_radar_tf if raw_radar_tf in VALID_RADAR_TIMEFRAMES else 'ALL'

    valid_radar_strategies = (
        'ALL', 'AUTO', 'TREND_BREAKOUT', 'VOLATILITY_SQUEEZE', 'MEAN_REVERSION',
        'TRIPLE_SUPERTREND', 'MODERATE_TREND', 'FUNDING_SQUEEZE', 'STUDIO_ACTIVE',
        'WATCHLIST',
    )
    raw_radar_strategy = (
        request.POST.get('radar_strategy') or request.GET.get('radar_strategy')
        or global_settings.strategy_mode or 'AUTO'
    ).strip().upper()
    radar_strategy = (
        raw_radar_strategy if raw_radar_strategy in valid_radar_strategies
        else (global_settings.strategy_mode or 'AUTO')
    )
    raw_side_filter = (request.POST.get('side_filter') or request.GET.get('side_filter') or 'BOTH').strip().upper()
    side_filter_state = raw_side_filter if raw_side_filter in ('BOTH', 'SHORT', 'LONG') else 'BOTH'
    tab = 'observed' if request.GET.get('tab') == 'observed' else 'passed'

    def _signals_redirect(*, r_strat=None, r_tf=None, s_filter=None):
        rs = r_strat or radar_strategy
        rt = r_tf or radar_tf
        sf = s_filter or side_filter_state
        return redirect(f"/signals/?account_id={account.id}&radar_tf={rt}&radar_strategy={rs}&side_filter={sf}&tab={tab}")

    if request.method == 'POST':
        action = request.POST.get('action', '').strip()

        if action == 'enable_signals_mode':
            if not request.user.is_staff:
                messages.error(request, "Изменение глобального режима доступно только администратору (staff).")
                return _signals_redirect()
            global_settings.execution_mode = 'SIGNALS'
            persisted_modes = {c[0] for c in SystemGlobalSettings.STRATEGY_MODE_CHOICES}
            if global_settings.strategy_mode not in persisted_modes:
                global_settings.strategy_mode = 'TRIPLE_SUPERTREND'
            global_settings.save(update_fields=['execution_mode', 'strategy_mode'])
            messages.success(
                request,
                f"Режим сигналов (SIGNALS) включён (активный режим стратегии: {global_settings.strategy_mode}). API-ключи биржи не требуются.",
            )
            return _signals_redirect()

        if action == 'set_strategy_mode':
            if not request.user.is_staff:
                messages.error(request, "Смена глобальной стратегии доступна только администратору (staff).")
                return _signals_redirect()
            chosen = (request.POST.get('scan_strategy') or '').strip().upper()
            persisted_modes = {c[0] for c in SystemGlobalSettings.STRATEGY_MODE_CHOICES}
            if chosen in persisted_modes:
                global_settings.strategy_mode = chosen
                global_settings.save(update_fields=['strategy_mode'])
                StrategyStudioService.sync_from_global_mode(chosen)
                RadarSnapshotService.invalidate(strategy_mode=chosen)
                RadarSnapshotService.invalidate(account=account)
                messages.success(request, f"Активная стратегия переключена на {chosen}.")
                return _signals_redirect(r_strat=chosen)
            messages.warning(request, "Неизвестная стратегия.")
            return _signals_redirect()

        if action == 'set_leverage_settings':
            if not request.user.is_staff:
                messages.error(request, "Настройки плеча доступны только администратору.")
                return _signals_redirect()
            mode = (request.POST.get('futures_leverage_mode') or '').strip().upper()
            if mode not in ('FIXED', 'AUTO'):
                messages.warning(request, "Неизвестный режим плеча.")
                return _signals_redirect()
            leverage = safe_int(request.POST.get('futures_leverage'))
            top_pairs = safe_int(request.POST.get('research_top_pairs'))
            cards_per_cycle = safe_int(request.POST.get('max_signal_cards_per_cycle'))
            pairs_by_liquidity = safe_int(request.POST.get('max_pairs_by_liquidity'))
            global_settings.futures_leverage_mode = mode
            global_settings.futures_leverage = max(1, min(3, leverage if leverage is not None else 1))
            global_settings.research_top_pairs = max(1, min(20, top_pairs if top_pairs is not None else 5))
            if cards_per_cycle is not None:
                global_settings.max_signal_cards_per_cycle = max(0, min(200, cards_per_cycle))
            if pairs_by_liquidity is not None:
                global_settings.max_pairs_by_liquidity = max(0, min(1000, pairs_by_liquidity))
            global_settings.save(update_fields=[
                'futures_leverage_mode', 'futures_leverage', 'research_top_pairs',
                'max_signal_cards_per_cycle', 'max_pairs_by_liquidity',
            ])
            RadarSnapshotService.invalidate(account=account)
            limit_label = global_settings.max_signal_cards_per_cycle or 'без ограничения'
            pairs_label = global_settings.max_pairs_by_liquidity or 'без ограничения'
            messages.success(
                request,
                f"Плечо: {mode} ({global_settings.futures_leverage}x), пар в ротации: "
                f"{global_settings.research_top_pairs}, карточек за цикл: {limit_label}, "
                f"пар по ликвидности: {pairs_label}.",
            )
            return _signals_redirect()

        if action == 'recompute_archive_outcomes':
            if not request.user.is_staff:
                messages.error(request, "Полный пересчёт архива доступен только администратору.")
                return _signals_redirect()
            call_command('reevaluate_outcomes', '--all')
            messages.success(request, "Итоги архива пересчитаны по полной истории.")
            return _signals_redirect()

        if action == 'save_telegram':
            if not request.user.is_staff:
                messages.error(request, "Настройка Telegram-бота доступна только администратору (staff).")
                return _signals_redirect()
            update_telegram_settings(
                global_settings,
                raw_token=request.POST.get('telegram_bot_token', ''),
                chat_id=request.POST.get('telegram_chat_id', ''),
                enabled=request.POST.get('telegram_alerts_enabled') in ('on', 'true', '1'),
            )
            messages.success(request, "Настройки Telegram-бота сохранены.")
            return _signals_redirect()

        if action == 'test_telegram':
            if not request.user.is_staff:
                messages.error(request, "Проверка Telegram-бота доступна только администратору (staff).")
                return _signals_redirect()
            ok = TelegramNotifier.send_message(
                "📡 <b>Crypto Combine — Пульт Сигналов</b>\n"
                "Проверка связи пройдена. Сюда будут приходить сигналы входа и команды переноса стопа."
            )
            if ok:
                messages.success(request, "Тестовое сообщение отправлено в Telegram.")
            else:
                messages.warning(
                    request,
                    "Не удалось отправить сообщение в Telegram. Проверьте токен бота, Chat ID и галочку «Включить алерты».",
                )
            return _signals_redirect()

        if action == 'update_manual_deposit':
            try:
                update_account_deposit_and_risk(
                    account,
                    balance_raw=request.POST.get('balance_usdt', ''),
                    risk_pct_raw=request.POST.get('max_risk_per_trade_pct', ''),
                    can_edit_global_risk=request.user.is_staff,
                )
                messages.success(
                    request,
                    f"Обновлено: депозит ${account.balance_usdt}, риск на сделку {RiskManager.get_active_policy().max_risk_per_trade_pct}%.",
                )
            except (ValueError, PermissionError) as exc:
                messages.error(request, str(exc))
            return _signals_redirect()

        if action == 'add_top_pairs':
            from apps.market_data.historical_importer import COIN_PRESETS, to_perp_symbol

            added = 0
            reactivated = 0
            for base in COIN_PRESETS['all_core']:
                if base == 'CSPR':
                    continue
                sym = to_perp_symbol(base)
                pair_obj, created_flag = TradingPair.objects.get_or_create(
                    exchange=account,
                    symbol=sym,
                    defaults={'base_asset': base, 'quote_asset': 'USDT', 'is_active': True},
                )
                if created_flag:
                    added += 1
                elif not pair_obj.is_active:
                    pair_obj.is_active = True
                    pair_obj.save(update_fields=['is_active'])
                    reactivated += 1
            messages.success(
                request,
                f"Пул монет обновлён на счёте {account.name}: добавлено {added}, активировано {reactivated}. "
                f"Теперь нажмите «Просканировать рынок сейчас».",
            )
            return _signals_redirect()

        if action in ('materialize_radar_signal', 'materialize_all_radar_signals'):
            messages.info(request, 'Идеи радара доступны только для наблюдения.')
            return _signals_redirect()

        if action == 'scan_now':
            from apps.execution.terminal_api import _resolve_auto_strategies

            scan_tf = request.POST.get('scan_timeframe') or '4h'
            if scan_tf not in ('ALL', '1h', '4h', '12h', '1d'):
                scan_tf = '4h'
            scan_tfs = ('1h', '4h', '12h', '1d') if scan_tf == 'ALL' else (scan_tf,)
            side_filter = side_filter_state
            allowed_sides = ('LONG', 'SHORT') if side_filter == 'BOTH' else (side_filter,)

            scan_strategy = (request.POST.get('scan_strategy') or global_settings.strategy_mode or 'AUTO').upper()
            if scan_strategy not in valid_radar_strategies:
                scan_strategy = 'AUTO'

            bases = list(pairs.values_list('base_asset', flat=True))
            influencer_ctx = InfluencerContextService.get_multi_source_context(
                limit=80, watchlist_bases=bases or None, user=request.user,
            )
            current_prices = {}
            scanned = 0
            created = 0
            skipped_open = 0
            errors = []
            try:
                collector = CryptoCollector(account.exchange_id, account)
                for p in pairs:
                    try:
                        metric = collector.fetch_and_save_derivatives(p.symbol, account)
                        for tf_item in scan_tfs:
                            collector.fetch_and_save_candles(p.symbol, tf_item, 260, account=account)
                        if scan_strategy in ('AUTO', 'ALL', 'MODERATE_TREND', 'FUNDING_SQUEEZE') and '1h' not in scan_tfs:
                            collector.fetch_and_save_candles(p.symbol, '1h', 260, account=account)
                        scanned += 1
                        if metric and metric.mark_price:
                            current_prices[p.symbol] = metric.mark_price

                        found_for_pair = False
                        one_h_anchor_tf = '1h' if '1h' in scan_tfs else scan_tfs[0]
                        for tf_item in scan_tfs:
                            if scan_strategy == 'STUDIO_ACTIVE':
                                sig = evaluate_active_strategy(
                                    p, account, global_settings, timeframe=tf_item, strategy_mode='STUDIO_ACTIVE', manual=True,
                                )
                                candidates_sigs = [sig]
                            else:
                                if scan_strategy == 'ALL':
                                    strats = [
                                        TrendBreakoutStrategy(timeframe=tf_item),
                                        VolatilitySqueezeStrategy(timeframe=tf_item),
                                        TripleSuperTrendStrategy(timeframe=tf_item),
                                        MeanReversionStrategy(timeframe=tf_item),
                                    ]
                                    if tf_item == one_h_anchor_tf:
                                        strats.extend([
                                            ModerateTrendStrategy.from_db(p.symbol, account),
                                            FundingOISqueezeStrategy.from_db(p.symbol, account),
                                        ])
                                elif scan_strategy == 'TREND_BREAKOUT':
                                    strats = [TrendBreakoutStrategy(timeframe=tf_item)]
                                elif scan_strategy == 'VOLATILITY_SQUEEZE':
                                    strats = [VolatilitySqueezeStrategy(timeframe=tf_item)]
                                elif scan_strategy == 'MEAN_REVERSION':
                                    strats = [MeanReversionStrategy(timeframe=tf_item)]
                                elif scan_strategy == 'AUTO':
                                    strats = _resolve_auto_strategies(p.symbol, account, timeframe=tf_item)
                                elif scan_strategy == 'MODERATE_TREND':
                                    strats = [ModerateTrendStrategy.from_db(p.symbol, account)]
                                elif scan_strategy == 'FUNDING_SQUEEZE':
                                    strats = [FundingOISqueezeStrategy.from_db(p.symbol, account)]
                                else:
                                    strats = [TripleSuperTrendStrategy(timeframe=tf_item)]
                                candidates_sigs = _evaluate_candidates(
                                    [(strat, getattr(strat, 'LABEL', '')) for strat in strats],
                                    p, account, scan_strategy, tf_item, stop_at_actionable=False,
                                )

                            for sig in candidates_sigs:
                                if sig.get('action') in allowed_sides:
                                    sig.setdefault('timeframe', tf_item)
                                    already_open = (
                                        Position.objects.filter(account=account, pair=p, status='OPEN').exists()
                                        or CarryPosition.objects.filter(account=account, pair=p, status='OPEN').exists()
                                    )
                                    if not already_open:
                                        proposal, size_usd, qty = _create_manual_signal_proposal(
                                            account, p, sig, influencer_ctx=influencer_ctx,
                                        )
                                        if proposal is not None:
                                            created += 1
                                            TelegramNotifier.send_signal_alert(
                                                sig,
                                                size_usd=size_usd if size_usd > 0 else None,
                                                qty=qty if qty > 0 else None,
                                                influencer_ctx=influencer_ctx,
                                            )
                                    else:
                                        skipped_open += 1
                                    found_for_pair = True
                                    break
                            if found_for_pair:
                                break
                    except Exception as pair_exc:
                        errors.append(f"{p.symbol}: {pair_exc}")
                trailing_updates = []
                if current_prices:
                    trailing_updates = ExecutionEngine.update_positions_trailing(
                        account, current_prices, modes={'MANUAL'},
                    )
                RadarSnapshotService.refresh_for_account(
                    account,
                    pairs=list(pairs),
                    strategy_modes={scan_strategy},
                    global_settings=global_settings,
                )
                summary = (
                    f"Скан [{scan_strategy}, {scan_tf}, {side_filter}] завершён: "
                    f"проверено пар {scanned}, новых сигналов {created}"
                )
                if skipped_open:
                    summary += f", уже открытых позиций: {skipped_open}"
                if trailing_updates:
                    summary += f", обновлений по открытым позициям: {len(trailing_updates)}"
                messages.success(request, summary + ".")
                if errors:
                    messages.warning(request, "Ошибки по отдельным парам: " + "; ".join(errors[:3]))
            except Exception as exc:
                messages.error(request, f"Не удалось выполнить сканирование: {exc}")
            return _signals_redirect(r_strat=scan_strategy, r_tf=scan_tf, s_filter=side_filter)

        if action in ('take_signal', 'skip_signal'):
            proposal_id = safe_int(request.POST.get('proposal_id'))
            if proposal_id is None:
                messages.warning(request, "Некорректный идентификатор сигнала.")
                return _signals_redirect()
            with transaction.atomic():
                proposal = (
                    TradeProposal.objects.select_for_update()
                    .filter(id=proposal_id, account=account, account__user=request.user, status='PENDING')
                    .select_related('account', 'pair')
                    .first()
                )
                if proposal is None:
                    messages.warning(request, "Сигнал уже обработан или не найден.")
                    return _signals_redirect()

                if action == 'skip_signal':
                    proposal.status = 'REJECTED'
                    proposal.decided_at = timezone.now()
                    proposal.save(update_fields=['status', 'decided_at'])
                    messages.info(request, f"Сигнал {proposal.side} {proposal.pair.symbol} пропущен.")
                    return _signals_redirect()

                if proposal.expires_at <= timezone.now():
                    proposal.status = 'EXPIRED'
                    proposal.decided_at = timezone.now()
                    proposal.save(update_fields=['status', 'decided_at'])
                    messages.warning(request, "Срок действия сигнала истёк — дождитесь следующей 4h свечи.")
                    return _signals_redirect()

                if not manual_card_passes(proposal, global_settings, timezone.now()):
                    messages.warning(request, 'Карточка не прошла проверку. Доступно только наблюдение.')
                    return _signals_redirect()

                try:
                    raw_entry = request.POST.get('actual_entry_price', '').strip().replace(',', '.')
                    raw_stop = request.POST.get('actual_stop_loss', '').strip().replace(',', '.')
                    raw_size = request.POST.get('actual_size_usd', '').strip().replace(',', '.')
                    entry = Decimal(raw_entry) if raw_entry else proposal.entry_price
                    stop = Decimal(raw_stop) if raw_stop else proposal.stop_loss_price
                    size_usd = Decimal(raw_size) if raw_size else proposal.size_usd
                except (InvalidOperation, TypeError, ValueError):
                    messages.error(request, "Некорректные значения цены входа, стопа или объёма.")
                    return _signals_redirect()

                if entry <= 0 or stop <= 0 or size_usd <= 0:
                    messages.error(request, "Цена входа, стоп и объём должны быть больше нуля.")
                    return _signals_redirect()
                if proposal.side == 'LONG' and stop >= entry:
                    messages.error(request, "Для LONG стоп-лосс должен быть ниже цены входа.")
                    return _signals_redirect()
                if proposal.side == 'SHORT' and stop <= entry:
                    messages.error(request, "Для SHORT стоп-лосс должен быть выше цены входа.")
                    return _signals_redirect()

                sig_meta = proposal.signal if isinstance(proposal.signal, dict) else {}
                step_r = sig_meta.get('step_r') or 1.0
                strategy_name = str(sig_meta.get('strategy') or 'triple_supertrend')
                try:
                    pos = ExecutionEngine.open_position(
                        account=proposal.account,
                        pair=proposal.pair,
                        side=proposal.side,
                        size_usd=size_usd,
                        entry_price=entry,
                        stop_loss_price=stop,
                        take_profit_price=proposal.take_profit_price,
                        mode='MANUAL',
                        trailing_step_r=step_r,
                        strategy_name=strategy_name,
                        leverage=sig_meta.get('recommended_leverage') or 1,
                    )
                    proposal.position = pos
                    proposal.status = 'CONFIRMED'
                    proposal.decided_at = timezone.now()
                    proposal.save(update_fields=['status', 'decided_at', 'position'])
                    messages.success(
                        request,
                        f"Сделка взята на сопровождение: {pos.side} {pos.pair.symbol} @ ${pos.entry_price}, "
                        f"стоп ${pos.stop_loss_price} (лесенка {step_r:g}R).",
                    )
                except Exception as exc:
                    messages.error(request, f"Не удалось взять сделку: {exc}")
                return _signals_redirect()

        if action == 'close_manual':
            pos_id = safe_int(request.POST.get('position_id'))
            pos = (
                Position.objects.filter(
                    id=pos_id, account__user=request.user, mode='MANUAL', status='OPEN',
                ).select_related('pair', 'account').first()
                if pos_id is not None else None
            )
            if pos is None:
                messages.warning(request, "Открытая ручная позиция не найдена.")
                return _signals_redirect()
            raw_exit = request.POST.get('actual_exit_price', '').strip().replace(',', '.')
            exit_price = None
            if raw_exit:
                try:
                    exit_price = Decimal(raw_exit)
                except (InvalidOperation, TypeError, ValueError):
                    messages.error(request, "Некорректная цена закрытия.")
                    return _signals_redirect()
                if exit_price <= 0:
                    messages.error(request, "Цена закрытия должна быть больше нуля.")
                    return _signals_redirect()
            try:
                closed_at = ExecutionEngine.close_manual_position(pos, exit_price=exit_price)
                messages.success(
                    request,
                    f"Позиция {pos.side} {pos.pair.symbol} закрыта в журнале по ${closed_at} "
                    f"(PnL: ${pos.realized_pnl}).",
                )
            except Exception as exc:
                messages.error(request, f"Ошибка закрытия позиции: {exc}")
            return _signals_redirect()

        if action == 'create_manual_position':
            symbol = request.POST.get('symbol', '').strip()
            side = request.POST.get('side', '').strip().upper()
            p = pairs.filter(symbol=symbol).first()
            if p is None or side not in ('LONG', 'SHORT'):
                messages.error(request, "Выберите пару и направление (LONG / SHORT).")
                return _signals_redirect()
            try:
                entry = Decimal(request.POST.get('entry_price', '').strip().replace(',', '.'))
                stop = Decimal(request.POST.get('stop_loss', '').strip().replace(',', '.'))
                raw_size = request.POST.get('size_usd', '').strip().replace(',', '.')
                raw_step = request.POST.get('trailing_step_r', '1.0').strip().replace(',', '.')
                step_r = Decimal(raw_step) if raw_step else Decimal('1.0')
                size_usd = (
                    Decimal(raw_size) if raw_size
                    else ExecutionEngine.calculate_position_size(account, p, entry, stop, policy=risk_policy)
                )
            except (InvalidOperation, TypeError, ValueError):
                messages.error(request, "Проверьте числовые поля формы ручной сделки.")
                return _signals_redirect()
            if entry <= 0 or stop <= 0 or size_usd <= 0:
                messages.error(request, "Цена входа, стоп и объём должны быть больше нуля.")
                return _signals_redirect()
            if side == 'LONG' and stop >= entry:
                messages.error(request, "Для LONG стоп должен быть ниже входа.")
                return _signals_redirect()
            if side == 'SHORT' and stop <= entry:
                messages.error(request, "Для SHORT стоп должен быть выше входа.")
                return _signals_redirect()
            try:
                pos = ExecutionEngine.open_position(
                    account=account,
                    pair=p,
                    side=side,
                    size_usd=size_usd,
                    entry_price=entry,
                    stop_loss_price=stop,
                    mode='MANUAL',
                    trailing_step_r=step_r,
                    strategy_name='manual_custom',
                )
                messages.success(
                    request,
                    f"Ручная позиция {pos.side} {pos.pair.symbol} на ${size_usd} добавлена на сопровождение.",
                )
            except Exception as exc:
                messages.error(request, f"Не удалось добавить позицию: {exc}")
            return _signals_redirect()

    # ---------- GET: сборка данных для Пульта Сигналов (без сетевых вызовов) ----------
    now = timezone.now()
    open_pair_ids = (
        set(Position.objects.filter(account=account, status='OPEN').values_list('pair_id', flat=True))
        | set(CarryPosition.objects.filter(account=account, status='OPEN').values_list('pair_id', flat=True))
    )
    pair_list = list(pairs)
    latest_metrics_by_pair: dict[int, DerivativesMetric] = fetch_latest_metrics_for_pairs(pair_list)
    current_prices_map: dict[str, Decimal] = {
        p.symbol: latest_metrics_by_pair[p.id].mark_price
        for p in pair_list
        if p.id in latest_metrics_by_pair and latest_metrics_by_pair[p.id].mark_price
    }

    if TradeProposal.objects.filter(account=account, status='PENDING', expires_at__lte=now).exists():
        rotate_stale_proposals(account, current_prices=current_prices_map, open_pair_ids=open_pair_ids)

    raw_proposals = list(
        TradeProposal.objects.filter(
            account=account, account__user=request.user, status='PENDING', expires_at__gt=now,
        )
        .select_related('pair', 'ai_verdict')
        .order_by('-created_at')
    )

    from apps.decision.fundamentals import (
        FundamentalRegimeService,
        describe_snapshot_human,
        explain_arbiter_impact,
    )
    review_version = _review_version(account, now)
    fresh_radar = _fresh_radar(account, now).select_related('pair').order_by('-computed_at', '-pk')
    groups = build_signal_lists(account, raw_proposals, fresh_radar, now, settings=global_settings)
    attach_latest_reviews(groups[tab], request.user)
    cards = {row['obj'].pk: row for rows in groups.values() for row in rows if row['obj']}

    try:
        fund_snapshot = FundamentalRegimeService.get_snapshot()
    except Exception:
        fund_snapshot = {'available': False, 'is_fresh': False, 'macro_regime': 'UNKNOWN', 'stress_score': 0}
    fund_human = describe_snapshot_human(fund_snapshot)
    arbiter_explain = explain_arbiter_impact(fund_snapshot)

    missing_prop_pair_ids = {
        prop.pair_id for prop in raw_proposals
        if prop.pair_id and prop.pair_id not in latest_metrics_by_pair
    }
    if missing_prop_pair_ids:
        latest_metrics_by_pair.update(fetch_latest_metrics_for_pairs(missing_prop_pair_ids))

    # Macro analogs need historical candles. Load only for one requested visible card.
    analog_id = safe_int(request.GET.get('analog'))
    active_cards = [row for row in groups[tab] if row['obj']]
    visible_ids = {row['obj'].pk for row in active_cards}
    pending_proposals = []
    for prop in raw_proposals:
        if prop.pk not in cards:
            continue
        show_analog = prop.pk == analog_id and prop.pk in visible_ids
        cards[prop.pk]['analog_requested'] = show_analog
        m = latest_metrics_by_pair.get(prop.pair_id)
        cards[prop.pk].update(
            _annotate_proposal(
                prop,
                analog_plain=_analog_plain_cached(prop.pair) if show_analog else '',
                account=account,
                risk_policy=risk_policy,
                current_price=m.mark_price if m else None,
                price_updated_at=m.timestamp if m else None,
            )
        )
        pending_proposals.append(cards[prop.pk])

    archived_base_qs = (
        TradeProposal.objects.filter(
            account=account, account__user=request.user,
            status__in=('EXPIRED', 'REJECTED', 'CONFIRMED', 'FAILED'),
        )
        .select_related('pair', 'position')
        .order_by('-decided_at', '-created_at')
    )
    # Сводка считается по всему архиву, а не по видимой странице: иначе
    # старые исходы молча выпадают из PnL и статистике нельзя верить.
    archived_all = list(archived_base_qs)
    archive_stats = SignalOutcomeEvaluator.summarize(archived_all)
    archive_filter = (request.GET.get('archive_filter') or 'all').strip().lower()
    if archive_filter not in ARCHIVE_FILTERS:
        archive_filter = 'all'
    archive_filter_qs = archived_base_qs.filter(_archive_filter_q(archive_filter))
    archive_filtered_total = archive_filter_qs.count()
    archive_pages = max(1, (archive_filtered_total + ARCHIVE_PAGE_SIZE - 1) // ARCHIVE_PAGE_SIZE)
    archive_page = safe_int(request.GET.get('archive_page')) or 1
    if archive_page < 1:
        archive_page = 1
    if archive_page > archive_pages:
        archive_page = archive_pages
    archive_start_index = (archive_page - 1) * ARCHIVE_PAGE_SIZE
    archived_raw = list(archive_filter_qs[archive_start_index:archive_start_index + ARCHIVE_PAGE_SIZE])
    archived_proposals = []
    for arch in archived_raw:
        ann = _annotate_proposal(arch, account=account, risk_policy=risk_policy)
        if arch.status == 'CONFIRMED':
            st_cls, st_label, arch_reason = 'ds-badge-long', 'Взят в работу', 'Открыта ручная позиция'
        elif arch.status == 'REJECTED':
            st_cls, st_label, arch_reason = 'ds-badge-muted', 'Пропущен', 'Отклонён пользователем'
        elif arch.status == 'FAILED':
            st_cls, st_label, arch_reason = 'ds-badge-short', 'Ошибка', arch.execution_error or 'Не удалось оформить'
        else:
            st_cls, st_label = 'ds-badge-warn', 'В архиве'
            arch_reason = arch.execution_error or 'Истёк срок актуальности сигнала'
        decided_dt = arch.decided_at or arch.expires_at or arch.created_at
        decided_display = timezone.localtime(decided_dt).strftime('%d.%m %H:%M') if decided_dt else '—'
        archived_proposals.append({
            **ann,
            'status_badge_cls': st_cls,
            'status_label': st_label,
            'archive_reason': arch_reason,
            'decided_display': decided_display,
            'outcome_entry_type_label': _OUTCOME_ENTRY_TYPE_LABELS.get(
                str(getattr(arch, 'outcome_entry_type', '') or '').strip().upper(), ''
            ),
        })
    archive_page_start = archive_start_index + 1 if archived_proposals else 0
    archive_page_end = archive_start_index + len(archived_proposals)
    archive_has_prev = archive_page > 1
    archive_has_next = archive_page < archive_pages

    raw_open_manual = (
        Position.objects.filter(account=account, mode='MANUAL', status='OPEN')
        .select_related('pair')
        .order_by('-opened_at')
    )
    manual_positions = [_annotate_manual_position(pos) for pos in raw_open_manual]

    closed_manual_positions = list(
        Position.objects.filter(account=account, mode='MANUAL', status='CLOSED')
        .select_related('pair')
        .order_by('-closed_at')[:15]
    )
    for cp in closed_manual_positions:
        cp.entry_fmt = _fmt_price(cp.entry_price)
        cp.exit_fmt = _fmt_price(cp.current_price)
        cp.display_symbol = _display_symbol(cp.pair.symbol if cp.pair else '')[0]
    # Итог по всем закрытым сделкам, а не по 15 показанным: иначе старые
    # сделки молча выпадают и «Итого» перестаёт быть итогом.
    closed_manual_pnl = sum(
        (
            Decimal(str(pnl))
            for pnl in Position.objects.filter(
                account=account, mode='MANUAL', status='CLOSED',
            ).values_list('realized_pnl', flat=True)
        ),
        Decimal('0'),
    )

    def _fmt_signal_dt(raw_ts) -> str:
        if not raw_ts:
            return ''
        try:
            dt = (
                datetime.fromisoformat(str(raw_ts).replace('Z', '+00:00'))
                if isinstance(raw_ts, str) else raw_ts
            )
            if timezone.is_naive(dt):
                dt = timezone.make_aware(dt, dt_timezone.utc)
            return timezone.localtime(dt).strftime('%d.%m.%Y %H:%M')
        except Exception:
            return ''

    pending_by_pair_id = {prop.pair_id: prop for prop in raw_proposals}

    live_scans = []
    radar_long = 0
    radar_short = 0
    in_proposals_cnt = 0
    open_pos_cnt = 0
    radar_only_cnt = 0

    snap_by_pair, snap_meta = RadarSnapshotService.get_or_compute_for_account(
        account,
        pair_list,
        strategy_mode=radar_strategy,
        global_settings=global_settings,
        metric_by_pair=latest_metrics_by_pair,
        compute_missing=False,
    )
    is_watchlist = str(radar_strategy or '').upper() == 'WATCHLIST'

    # Заявку сопоставляем со связкой, а не только с парой: у пары может быть
    # несколько связок, и заявка одной не должна «подсвечивать» другую.
    pending_by_link: dict[tuple, object] = {}
    for prop in raw_proposals:
        prop_signal = prop.signal if isinstance(prop.signal, dict) else {}
        pending_by_link.setdefault(
            (
                prop.pair_id,
                str(prop_signal.get('strategy') or ''),
                str(prop_signal.get('timeframe') or ''),
            ),
            prop,
        )

    def _append_live_scan(p, snap, scan, matched_prop, has_open):
        nonlocal radar_long, radar_short, in_proposals_cnt, open_pos_cnt, radar_only_cnt
        act = str(scan.get('action') or 'HOLD').upper()
        reconcile_status = ''
        if act in ('LONG', 'SHORT'):
            if act == 'LONG':
                radar_long += 1
            else:
                radar_short += 1
            if matched_prop is not None:
                reconcile_status = 'proposal'
                in_proposals_cnt += 1
            elif has_open:
                reconcile_status = 'open_position'
                open_pos_cnt += 1
            else:
                reconcile_status = 'radar_only'
                radar_only_cnt += 1

        metric = latest_metrics_by_pair.get(p.id)
        mark_price = (
            metric.mark_price
            if (metric and metric.mark_price is not None)
            else (snap.mark_price if snap else None)
        )
        if metric and metric.funding_rate is not None:
            funding_pct = float(metric.funding_rate * 100)
        elif snap and snap.funding_rate is not None:
            funding_pct = float(snap.funding_rate * 100)
        else:
            funding_pct = None

        live_scans.append({
            'pair': p,
            'scan': scan,
            'reconcile_status': reconcile_status,
            'proposal_id': matched_prop.id if matched_prop else None,
            'has_open_position': has_open,
            'has_card': matched_prop is not None,
            'mark_price': mark_price,
            'funding_pct': funding_pct,
            'updated_at': metric.timestamp if metric else (snap.computed_at if snap else None),
            '_matched_prop': matched_prop,
        })

    def _finalize_live_scan(row):
        matched_prop = row.pop('_matched_prop', None)
        scan = row['scan']
        p = row['pair']
        ai_row = None
        if matched_prop is not None:
            # Обратный OneToOne без связанной строки бросает исключение, а не
            # возвращает None: отсутствие вердикта — норма, а не ошибка.
            try:
                verdict = matched_prop.ai_verdict
            except ObjectDoesNotExist:
                verdict = None
            if verdict is not None:
                ai_row = _ai_verdict_row(verdict)
        mark_price = row['mark_price']
        row.update({
            'display_symbol': _display_symbol(p.symbol)[0],
            'tf_matrix': scan.get('tf_matrix') or [],
            'signal_at_display': _fmt_signal_dt(scan.get('signal_at')),
            'proposal_created_display': _fmt_signal_dt(matched_prop.created_at) if matched_prop else '',
            'ai': ai_row,
            'mark_price_fmt': _fmt_price(mark_price) if mark_price else None,
        })
        return row

    for p in pair_list:
        snap = snap_by_pair.get(p.id)
        multi_scan = dict(snap.scan_payload or {}) if snap else {}
        link_payloads = multi_scan.get('links') if is_watchlist else None
        if is_watchlist:
            # В режиме набора радар показывает только связки плана: пары вне
            # набора не торгуются, и строка «входы отключены» была шумом.
            if not isinstance(link_payloads, list) or not link_payloads:
                continue
            scans = [dict(item) for item in link_payloads if isinstance(item, dict)]
            if radar_tf != 'ALL':
                scans = [s for s in scans if str(s.get('timeframe') or '') == radar_tf]
        elif radar_tf == 'ALL':
            scans = [multi_scan]
        else:
            evals_by_tf = multi_scan.get('evals_by_tf') or {}
            tf_entry = evals_by_tf.get(radar_tf)
            scan = dict(tf_entry) if isinstance(tf_entry, dict) else dict(multi_scan)
            scan['tf_matrix'] = multi_scan.get('tf_matrix') or []
            scans = [scan]

        has_open = p.id in open_pair_ids
        for scan in scans:
            if is_watchlist:
                matched_prop = pending_by_link.get((
                    p.id,
                    str(scan.get('strategy') or ''),
                    str(scan.get('timeframe') or ''),
                ))
            else:
                matched_prop = pending_by_pair_id.get(p.id)
            _append_live_scan(p, snap, scan, matched_prop, has_open)
    live_scans.sort(key=lambda r: (
        0 if r['scan'].get('action') in ('LONG', 'SHORT') else 1,
        r['pair'].symbol,
        str(r['scan'].get('timeframe') or ''),
    ))
    live_scans_total = len(live_scans)
    live_scans_pages = max(1, (live_scans_total + LIVE_SCANS_PAGE_SIZE - 1) // LIVE_SCANS_PAGE_SIZE)
    live_scans_page = safe_int(request.GET.get('lr_page')) or 1
    if live_scans_page < 1:
        live_scans_page = 1
    if live_scans_page > live_scans_pages:
        live_scans_page = live_scans_pages
    live_scans_start = (live_scans_page - 1) * LIVE_SCANS_PAGE_SIZE
    live_scans_page_rows = [
        _finalize_live_scan(row)
        for row in live_scans[live_scans_start:live_scans_start + LIVE_SCANS_PAGE_SIZE]
    ]
    live_scans_has_prev = live_scans_page > 1
    live_scans_has_next = live_scans_page < live_scans_pages
    radar_counts = {
        'total': len(live_scans),
        'signals': radar_long + radar_short,
        'long': radar_long,
        'short': radar_short,
        'hold': len(live_scans) - radar_long - radar_short,
        'in_proposals': in_proposals_cnt,
        'open_positions': open_pos_cnt,
        'radar_only': radar_only_cnt,
    }
    radar_tf_options = [
        ('1h', '1h'),
        ('4h', '4h'),
        ('12h', '12h'),
        ('1d', '24h (1d)'),
        ('ALL', 'Все (лучший по ТФ)'),
    ]

    bases = list(pairs.values_list('base_asset', flat=True))
    influencer_ctx = InfluencerContextService.get_multi_source_context(
        limit=80, watchlist_bases=bases or None, user=request.user,
    )
    heartbeat = SystemHeartbeat.objects.filter(name='market_data_scheduler').first()
    scheduler_status = RuntimeServiceManager.status().get('scheduler', {})
    scheduler_external = RuntimeServiceManager.external_scheduler_active()
    # Работает ли планировщик, решает свежесть heartbeat: внешний воркер не
    # выставляет флаг `running` в памяти веб-процесса, и без этого страница
    # показывала «Авто-сканер на паузе» при идущих циклах.
    scheduler_status = {
        **scheduler_status,
        **RuntimeServiceManager.scheduler_activity(),
    }
    tz_label = _tz_short_label()

    # Состояние внешнего воркера берём только из существующих API: PID-файл
    # из manage.py и свежая heartbeat-метка. Никаких запусков/остановок здесь.
    launch = read_launch()
    hb_details = (heartbeat.details or {}) if heartbeat else {}
    hb_pid = hb_details.get('pid')
    hb_pid_valid = isinstance(hb_pid, int) and not isinstance(hb_pid, bool)
    worker_active = bool(scheduler_external)
    worker_managed = bool(
        worker_active
        and launch
        and hb_details.get('source') == 'worker'
        and hb_pid_valid
        and hb_pid == launch.get('pid')
    )
    worker_pid = hb_pid if worker_managed else None
    data_as_of_display = _fmt_signal_dt(heartbeat.last_seen) if heartbeat else None

    # Рассинхрон версий: воркер стартовал на старом коммите. Это главная
    # причина «дефектов», которых в коде уже нет, поэтому предупреждение
    # ставится выше остальных блоков страницы. Свежесть heartbeat передаётся
    # обязательно: у остановленного воркера в базе остаётся последняя запись.
    process_stale = describe_stale_process(
        hb_details, heartbeat.last_seen if heartbeat else None,
    )

    btc_div = None
    try:
        from apps.decision.models import DivergenceSnapshot
        btc_div = DivergenceSnapshot.objects.filter(asset='BTC').order_by('-computed_at').first()
    except Exception:
        btc_div = None

    # Рабочий набор: что включено и что об этом говорит гейт.
    # Прогресс набора считается по уже оценённым живым сделкам: основная
    # работа сейчас — набрать 30 сделок для промежуточного среза и 100 для
    # решения о стратегии. Оператор не должен складывать это вручную.
    live_counts = _plan_live_counts(account)
    # Теневая сводка считается один раз на страницу: в строках связок — только
    # выборка по ключу. Отдельный запрос по отклонённым не нужен.
    # Падение сводки не должно ронять /signals/ в 500: это страница, по которой
    # оператор смотрит карточки. Пустая сводка — честный ноль, а не прочерк.
    try:
        ai_shadow = _plan_shadow_summary(account)
    except Exception as exc:
        logger.warning("Теневая сводка ИИ не посчиталась: %s", exc)
        ai_shadow = _empty_shadow_summary()
    # Состояние ИИ — свойство счёта, а не связки: ключ и очередь одни на всех.
    # Конфигурация бывает битой (провайдер без ключа, кривые настройки), и
    # страница обязана отрисоваться всё равно: отсюда try/except и False/0.
    ai_configured = False
    ai_pending = 0
    # Отдельный флаг для случая, когда «нет ключа» — неправда: сломан импорт
    # или упал is_configured. Оператор читает экран, а не лог, и бейдж не
    # должен приписывать поломку кода отсутствию ключа.
    ai_status_error = False
    # Ключ есть, а проход выключен флагом: карточки копятся без вердикта, и
    # без бейджа «Без вердикта ИИ: N» растёт вечно и читается как поломка.
    ai_pass_disabled = False
    try:
        from apps.decision.verdicts import SignalVerdictService
    except Exception as exc:
        logger.warning("AI verdict service недоступен: %s", exc)
        ai_status_error = True
        SignalVerdictService = None
    if SignalVerdictService is not None:
        try:
            ai_configured = bool(SignalVerdictService.is_configured())
        except Exception as exc:
            logger.warning("AI is_configured упал: %s", exc)
            ai_configured = False
            ai_status_error = True
        try:
            ai_pending = int(SignalVerdictService.pending_count(account))
        except Exception as exc:
            logger.warning("AI pending_count упал: %s", exc)
            ai_pending = 0
        try:
            # Модульный импорт: локальный `import` сделал бы имя локальным на
            # всю функцию и сломал бы более раннее обращение к настройкам.
            ai_pass_disabled = bool(
                ai_configured and not SystemGlobalSettings.get_settings().ai_verdict_enabled
            )
        except Exception as exc:
            logger.warning("AI флаг прохода не прочитан: %s", exc)
            ai_pass_disabled = False
    plan_rows = []
    plan_links = list(
        SignalPlanLink.objects.filter(pair__exchange=account)
        .select_related('pair')
        .order_by('priority', 'id')
    )
    # Existing LIVE plan panel uses its own evidence, separate from manual ideas.
    plan_results = latest_by_plan(BacktestResult, {link.pair_id for link in plan_links})
    for link in plan_links:
        result = plan_results.get((link.pair_id, link.strategy, link.timeframe))
        decision = ResearchGate.evaluate_result(result, global_settings) if result else None
        metrics = (result.metrics or {}) if result else {}
        pf = metrics.get('profit_factor')
        link_key = (link.pair.symbol, link.strategy, link.timeframe)
        live = live_counts.get(link_key) or {}
        # Связки может не быть в per_link вовсе — это ноль отклонённых, а не
        # отсутствие данных: ноль здесь факт, а не прочерк.
        ai_link = ai_shadow['per_link'].get(link_key) or {}
        live_trades = int(live.get('count') or 0)
        plan_rows.append({
            'symbol': link.pair.symbol,
            'strategy': link.strategy,
            'strategy_label': PLAN_STRATEGY_LABELS.get(link.strategy, link.strategy),
            'timeframe': link.timeframe,
            'trades': result.oos_trades if result else None,
            'profit_factor': round(float(pf), 2) if pf is not None else None,
            'max_drawdown_pct': (
                round(float(result.oos_max_drawdown_pct), 1) if result else None
            ),
            'gate_allowed': bool(decision.allowed) if decision else None,
            'gate_reason': decision.reason if decision else 'нет бэктеста',
            'is_enabled': link.is_enabled,
            'live_trades': live_trades,
            'live_wins': int(live.get('wins') or 0),
            'live_losses': int(live.get('losses') or 0),
            'live_profit_factor': _live_profit_factor(live),
            'live_pnl_usd': round(float(live.get('total_pnl') or 0), 2),
            'ai_rejected': int(ai_link.get('rejected') or 0),
            'ai_rejected_total': int(ai_link.get('rejected_total') or 0),
            'ai_rejected_pf': ai_link.get('pf'),
            'progress_30_pct': min(100, round(live_trades / 30 * 100)),
            'progress_100_pct': min(100, round(live_trades / 100 * 100)),
        })

    # План задаётся для конкретного счёта. Если у выбранного счёта его нет,
    # подсказываем, где он настроен: совет запускать seed_watchlist создал бы
    # второй план не на том счёте и размыл статистику.
    plan_other_account = None
    if not plan_rows:
        plan_other_account = (
            ExchangeAccount.objects.filter(
                user=request.user,
                pairs__signal_plan_links__is_enabled=True,
            )
            .exclude(id=account.id)
            .distinct()
            .order_by('id')
            .first()
        )

    passed_empty_reason = (
        _signals_passed_empty_reason(
            account, plan_links, plan_other_account, groups, raw_proposals,
        )
        if tab == 'passed' and not groups['passed'] else None
    )
    signal_breakdown = _signals_breakdown(raw_proposals, groups)

    study_only = request.GET.get('compare') == 'study'
    ideas = SignalIdea.objects.filter(account=account, pair__exchange=account)
    if study_only:
        ideas = ideas.filter(pair__symbol__in=SYMBOLS, timeframe__in=['1h', '4h'],
                             strategy__in=['triple_supertrend', 'trend_breakout'])
    context = {
        'nav_active': 'signals',
        'study_only': study_only,
        'moves': panel(account),
        'accounts': accounts,
        'account': account,
        'pairs': pairs,
        'global_settings': global_settings,
        'risk_policy': risk_policy,
        'pending_proposals': pending_proposals,
        'pending_ids': [p.pk for p in raw_proposals],
        'review_version': review_version,
        'review_expiry': min((row['idea'].expires_at for rows in groups.values() for row in rows), default=None),
        'tab': tab,
        'passed': groups['passed'],
        'observed': groups['observed'],
        'active_cards': active_cards,
        'idea_stats': summarize_ideas(ideas.select_related('pair').order_by('-created_at', '-pk')[:500]),
        'observed_radar': [row for row in groups['observed'] if not row['obj']],
        'archived_proposals': archived_proposals,
        'archive_stats': archive_stats,
        'archive_filter': archive_filter,
        'archive_filtered_total': archive_filtered_total,
        'archive_page': archive_page,
        'archive_pages': archive_pages,
        'archive_page_start': archive_page_start,
        'archive_page_end': archive_page_end,
        'archive_has_prev': archive_has_prev,
        'archive_has_next': archive_has_next,
        'archive_prev_page': archive_page - 1 if archive_has_prev else None,
        'archive_next_page': archive_page + 1 if archive_has_next else None,
        'outcome_label_hint': _OUTCOME_LABEL_HINT,
        'manual_positions': manual_positions,
        'closed_manual_positions': closed_manual_positions,
        'closed_manual_pnl': closed_manual_pnl.quantize(Decimal('0.01')),
        'live_scans': live_scans_page_rows,
        'live_scans_total': live_scans_total,
        'live_scans_page': live_scans_page,
        'live_scans_pages': live_scans_pages,
        'live_scans_page_size': LIVE_SCANS_PAGE_SIZE,
        'live_scans_has_prev': live_scans_has_prev,
        'live_scans_has_next': live_scans_has_next,
        'live_scans_prev_page': live_scans_page - 1 if live_scans_has_prev else None,
        'live_scans_next_page': live_scans_page + 1 if live_scans_has_next else None,
        'radar_counts': radar_counts,
        'radar_tf': radar_tf,
        'radar_tf_options': radar_tf_options,
        'radar_strategy': radar_strategy,
        'plan_rows': plan_rows,
        'plan_other_account': plan_other_account,
        'passed_empty_reason': passed_empty_reason,
        'signal_breakdown': signal_breakdown,
        'ai_shadow': ai_shadow,
        'ai_configured': ai_configured,
        'ai_status_error': ai_status_error,
        'ai_pending': ai_pending,
        'ai_pass_disabled': ai_pass_disabled,
        'process_stale': process_stale,
        'side_filter': side_filter_state,
        'influencer_ctx': influencer_ctx,
        'fund_snapshot': fund_snapshot,
        'fund_human': fund_human,
        'arbiter_explain': arbiter_explain,
        'btc_divergence': btc_div,
        'heartbeat': heartbeat,
        # Пустой снимок рынка — цикл идёт по одной паре и не влезает в интервал.
        # Оператор должен видеть это на странице, а не только в логе.
        'snapshot_degraded': (not hb_details.get('snapshot_ok', True)) if heartbeat else False,
        'scheduler_status': scheduler_status,
        'scheduler_external': scheduler_external,
        'worker_active': worker_active,
        'worker_managed': worker_managed,
        'worker_pid': worker_pid,
        'data_as_of_display': data_as_of_display,
        'radar_snapshot_age_minutes': (
            snap_meta['age_minutes'] if snap_meta['oldest_computed_at'] is not None else None
        ),
        'radar_snapshots_stale': bool(snap_meta['is_stale']),
        'tz_label': tz_label,
    }
    return render(request, 'signals_desk.html', context)


@login_required
def api_signals_live_view(request):
    """Live price refresh + stale-signal rotation endpoint for Signals Desk."""
    if request.method != 'GET':
        return JsonResponse({'ok': False, 'error': 'Метод не поддерживается.'}, status=405)

    accounts = ExchangeAccount.objects.filter(user=request.user).order_by('id')
    if not accounts.exists():
        return JsonResponse({'ok': False, 'error': 'Нет биржевого аккаунта.'}, status=404)

    account_id = safe_int(request.GET.get('account_id'))
    account = accounts.filter(id=account_id).first() if account_id is not None else accounts.first()
    if account is None:
        account = accounts.first()

    pairs = list(TradingPair.objects.filter(exchange=account, is_active=True).order_by('symbol'))
    do_refresh = request.GET.get('refresh') in ('1', 'true', 'yes')

    current_prices: dict[str, Decimal] = {}
    latest_metrics_by_pair: dict[int, DerivativesMetric] = {}
    if do_refresh and pairs:
        try:
            collector = CryptoCollector(account.exchange_id, account)
            for p in pairs:
                try:
                    m = collector.fetch_and_save_derivatives(p.symbol, account)
                    if m is not None:
                        latest_metrics_by_pair[p.id] = m
                        if m.mark_price:
                            current_prices[p.symbol] = m.mark_price
                except Exception:
                    continue
        except Exception:
            pass

    missing_pairs = [p for p in pairs if p.id not in latest_metrics_by_pair]
    if missing_pairs:
        latest_metrics_by_pair.update(fetch_latest_metrics_for_pairs(missing_pairs))
    for p in pairs:
        m = latest_metrics_by_pair.get(p.id)
        if m is not None and m.mark_price:
            current_prices.setdefault(p.symbol, m.mark_price)

    if do_refresh and current_prices:
        try:
            ExecutionEngine.update_positions_trailing(account, current_prices, modes={'MANUAL'})
        except Exception:
            pass

    now = timezone.now()
    if do_refresh or TradeProposal.objects.filter(account=account, status='PENDING', expires_at__lte=now).exists():
        rotated = rotate_stale_proposals(account, current_prices=current_prices)
    else:
        rotated = []

    pending = list(
        TradeProposal.objects.filter(
            account=account, account__user=request.user, status='PENDING', expires_at__gt=now,
        )
        .select_related('pair')
        .order_by('-created_at')
    )
    missing_prop_pair_ids = {
        prop.pair_id for prop in pending
        if prop.pair_id and prop.pair_id not in latest_metrics_by_pair
    }
    if missing_prop_pair_ids:
        latest_metrics_by_pair.update(fetch_latest_metrics_for_pairs(missing_prop_pair_ids))

    risk_policy = RiskManager.get_active_policy()
    proposals_payload = {}
    for prop in pending:
        m = latest_metrics_by_pair.get(prop.pair_id)
        ann = _annotate_proposal(
            prop,
            account=account,
            risk_policy=risk_policy,
            current_price=m.mark_price if m else None,
            price_updated_at=m.timestamp if m else None,
        )
        proposals_payload[str(prop.id)] = {
            'id': prop.id,
            'symbol': prop.pair.symbol if prop.pair else '',
            'current_price_fmt': ann['current_price_fmt'],
            'entry_diff_label': ann['entry_diff_label'],
            'entry_diff_tone': ann['entry_diff_tone'],
            'price_age_label': ann['price_age_label'],
            'expires_in_label': ann['expires_in_label'],
        }

    archived_count = TradeProposal.objects.filter(
        account=account, account__user=request.user,
        status__in=('EXPIRED', 'REJECTED', 'CONFIRMED', 'FAILED'),
    ).count()
    scheduler_status = RuntimeServiceManager.status().get('scheduler', {})
    hb = SystemHeartbeat.objects.filter(name='market_data_scheduler').first()
    last_hb = timezone.localtime(hb.last_seen).strftime('%d.%m %H:%M') if hb and hb.last_seen else ''
    snapshots_age_minutes, snapshots_stale = _snapshot_freshness_for_account(account)
    from apps.core.scheduler_observability import scheduler_state_payload

    activity = RuntimeServiceManager.scheduler_activity()
    effective_payload = scheduler_state_payload(legacy_activity=activity)
    scheduler_payload = {
        **effective_payload,
        'interval_min': scheduler_status.get('interval_min') or 5,
        'last_heartbeat_display': last_hb,
        'snapshots_age_minutes': snapshots_age_minutes,
        'snapshots_stale': snapshots_stale,
    }
    return JsonResponse({
        'ok': True,
        'pending_ids': [p.id for p in pending],
        'review_version': _review_version(account, now),
        'server_time': now.timestamp(),
        'pending_count': len(pending),
        'archived_count': archived_count,
        'rotated': rotated,
        'proposals': proposals_payload,
        'tz_label': _tz_short_label(),
        'radar_snapshot_age_minutes': snapshots_age_minutes,
        'radar_snapshots_stale': snapshots_stale,
        'scheduler': scheduler_payload,
    })
