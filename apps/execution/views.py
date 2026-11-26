import logging
from decimal import Decimal, InvalidOperation
import ccxt
from django.shortcuts import render, redirect
from django.http import JsonResponse
from django.db import transaction
from django.utils import timezone
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from apps.accounts.models import UserTradingProfile, SystemGlobalSettings
from apps.core.runtime_manager import RuntimeServiceManager
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.exchanges.health import ExchangeHealth
from apps.market_data.quality import DataQualityChecker
from apps.market_data.models import DerivativesMetric
from apps.market_data.services import CryptoCollector
from apps.execution.models import Position, Order, TradeProposal
from apps.risk.services import RiskManager
from apps.execution.services import ExecutionEngine
from apps.strategies.services import (
    FundingOISqueezeStrategy,
    TripleSuperTrendStrategy,
    build_trailing_ladder,
)
from apps.strategies.gate import ResearchGate
from apps.strategies.orchestrator import Orchestrator
from apps.strategies.carry import CarryAnalyzer
from apps.strategies.models import BacktestResult, CarryPosition
from apps.strategies.backtest import BacktestEngine
from apps.core.models import SystemHeartbeat
from apps.execution.models import ReconciliationEvent
from apps.decision.influencer_context import InfluencerContextService
from apps.decision.services import LLMSanityChecker
from apps.decision.telegram import TelegramNotifier
from apps.market_data.tasks import _create_manual_signal_proposal


logger = logging.getLogger(__name__)


def _pair_or_empty(pair) -> str:
    """Безопасное получение symbol: POST-обработчики не должны падать, если пара не выбрана."""
    return pair.symbol if pair else ""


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

    account_id = request.GET.get('account_id')
    account = accounts.filter(id=account_id).first() if account_id else accounts.first()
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
            return redirect(f"/?account_id={account.id}&symbol={_pair_or_empty(pair)}")

        # Подключение любой новой биржи из CCXT
        if action == "add_exchange":
            raw_exchange = request.POST.get("acc_exchange_id", "").strip().lower()
            name = request.POST.get("acc_name", "").strip() or f"Биржа {raw_exchange.upper()}"
            api_key = request.POST.get("acc_api_key", "").strip()
            api_secret = request.POST.get("acc_api_secret", "").strip()
            api_password = request.POST.get("acc_api_password", "").strip()
            is_testnet = request.POST.get("acc_is_testnet") == "on"

            # Проверяем, существует ли биржа в CCXT
            if raw_exchange not in ccxt.exchanges:
                messages.error(request, f"Биржа '{raw_exchange}' не найдена в каталоге CCXT. Выберите существующую из списка.")
                return redirect(f"/?account_id={account.id}")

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
            return redirect(f"/?account_id={new_acc.id}")

        # 2.2 Редактирование API-ключей
        elif action == "update_api_keys":
            account.api_key = request.POST.get("api_key", "").strip()
            account.api_secret = request.POST.get("api_secret", "").strip()
            account.api_password = request.POST.get("api_password", "").strip()
            account.is_testnet = request.POST.get("is_testnet") == "on"
            account.save()
            messages.success(request, f"🔐 API-ключи для биржи {account.name} сохранены!")
            return redirect(f"/?account_id={account.id}")

        # 2.3 Удаление биржевого аккаунта
        elif action == "delete_exchange":
            del_id = request.POST.get("account_id")
            if accounts.count() > 1:
                ExchangeAccount.objects.filter(id=del_id, user=request.user).delete()
                messages.info(request, "Биржевой аккаунт удален.")
            next_acc = ExchangeAccount.objects.filter(user=request.user).first()
            return redirect(f"/?account_id={next_acc.id}")

        # 2.35 Проверка API подключённой биржи (только чтение)
        elif action == "check_exchange":
            check_id = request.POST.get("account_id")
            target = accounts.filter(id=check_id).first()
            if not target:
                messages.error(request, "Аккаунт для проверки не найден.")
                return redirect(f"/?account_id={account.id}")
            result = ExchangeHealth.check_api(target)
            level = messages.success if result['ok'] else messages.warning
            level(request, " · ".join(result['messages']))
            return redirect(f"/?account_id={target.id}")

        # 2.4 Включение/отключение монеты (чекбокс)
        elif action == "toggle_coin":
            symbol = request.POST.get("symbol", "").strip().upper()
            enable = request.POST.get("enable") == "1"

            # Авто-форматирование под дериватив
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
                return redirect(f"/?account_id={account.id}")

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
                messages.info(request, f"Монета {symbol} отключена от торговли.")
            return redirect(f"/?account_id={account.id}&symbol={symbol}")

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
            return redirect(f"/?account_id={account.id}")

        # 2.6 Принудительное обновление рынка
        elif action == "refresh_data":
            active_p = TradingPair.objects.filter(exchange=account, is_active=True)
            for p in active_p:
                try:
                    collector.fetch_and_save_derivatives(p.symbol, account)
                except Exception:
                    pass
            messages.success(request, f"🔄 Метрики по активным монетам биржи {account.name} обновлены!")
            return redirect(f"/?account_id={account.id}")

        # 2.8 Запуск оптимизатора Optuna
        elif action == "run_optuna":
            symbol = request.POST.get("symbol", "").strip() or _pair_or_empty(pair)
            if not symbol:
                messages.error(request, "Символ для оптимизации не определен.")
                return redirect(f"/?account_id={account.id}")
            try:
                trials = max(1, min(100, int(request.POST.get("trials", 20))))
            except (TypeError, ValueError):
                trials = 20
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
            return redirect(f"/?account_id={account.id}&symbol={symbol}")

        # 2.8b Walk-forward бэктест (research gate)
        elif action == "run_backtest":
            symbol = request.POST.get("symbol", "").strip() or _pair_or_empty(pair)
            strategy_name = request.POST.get("strategy", "moderate_trend")
            if not symbol:
                messages.error(request, "Символ для бэктеста не определён.")
                return redirect(f"/?account_id={account.id}")
            target_pair = TradingPair.objects.filter(exchange=account, symbol=symbol).first() or pair
            try:
                train_days = max(14, min(365, int(request.POST.get("train_days", 90))))
                test_days = max(7, min(180, int(request.POST.get("test_days", 30))))
                result = BacktestEngine.run_walk_forward(
                    target_pair, strategy=strategy_name, timeframe='1h',
                    train_days=train_days, test_days=test_days, step_days=test_days,
                )
                if result.status == 'INSUFFICIENT':
                    messages.warning(request, f"Бэктест: недостаточно данных — {result.failure_reason}")
                elif result.status == 'PASSED':
                    messages.success(
                        request,
                        f"✅ OOS положительный: net {result.oos_net_return_pct}%, "
                        f"DD {result.oos_max_drawdown_pct}%, сделок {result.oos_trades}, "
                        f"DSR {result.deflated_sharpe}. LIVE gate: "
                        f"{'PASS' if result.approved_for_live else 'BLOCK'}."
                    )
                else:
                    messages.warning(
                        request,
                        f"❌ OOS отрицательный: net {result.oos_net_return_pct}%, "
                        f"DD {result.oos_max_drawdown_pct}%, сделок {result.oos_trades}. "
                        f"LIVE остаётся заблокированным."
                    )
            except Exception as e:
                messages.error(request, f"Ошибка бэктеста: {e}")
            return redirect(f"/?account_id={account.id}&symbol={symbol}")

        # 2.9 Ручное подтверждение гибридного входа
        elif action in ("confirm_proposal", "reject_proposal"):
            proposal_id = request.POST.get("proposal_id")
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
                    return redirect(f"/?account_id={account.id}")

                if proposal.is_expired:
                    proposal.status = "EXPIRED"
                    proposal.decided_at = timezone.now()
                    proposal.save(update_fields=["status", "decided_at"])
                    messages.warning(request, "Proposal expired before confirmation.")
                    return redirect(f"/?account_id={proposal.account_id}")

                if action == "reject_proposal":
                    proposal.status = "REJECTED"
                    proposal.decided_at = timezone.now()
                    proposal.save(update_fields=["status", "decided_at"])
                    messages.info(request, "Proposal rejected.")
                    return redirect(f"/?account_id={proposal.account_id}")

                if proposal.mode == "LIVE":
                    if not global_settings.allow_live_trading:
                        proposal.status = "FAILED"
                        proposal.execution_error = "LIVE trading is disabled in global settings."
                        proposal.decided_at = timezone.now()
                        proposal.save(update_fields=["status", "execution_error", "decided_at"])
                        messages.error(request, "LIVE proposal refused: LIVE trading is disabled.")
                        return redirect(f"/?account_id={proposal.account_id}")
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
                        return redirect(f"/?account_id={proposal.account_id}")

                try:
                    sig_meta = proposal.signal if isinstance(proposal.signal, dict) else {}
                    ExecutionEngine.open_position(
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
                    )
                    proposal.status = "CONFIRMED"
                    proposal.decided_at = timezone.now()
                    proposal.save(update_fields=["status", "decided_at"])
                    messages.success(request, "Proposal confirmed and executed through RiskGuard.")
                except Exception as exc:
                    proposal.status = "FAILED"
                    proposal.execution_error = str(exc)
                    proposal.decided_at = timezone.now()
                    proposal.save(update_fields=["status", "execution_error", "decided_at"])
                    messages.error(request, f"Proposal execution failed: {exc}")
                return redirect(f"/?account_id={proposal.account_id}&symbol={proposal.pair.symbol}")

        elif action == "approve_hybrid":
            side = request.POST.get("side", "").strip().upper()
            symbol = request.POST.get("symbol")
            p = TradingPair.objects.filter(exchange=account, symbol=symbol).first()

            # Валидация входа: side, пара, корректные положительные цены
            if side not in ('LONG', 'SHORT'):
                messages.error(request, f"Некорректное направление сделки: '{side}'. Ожидалось LONG или SHORT.")
                return redirect(f"/?account_id={account.id}&symbol={_pair_or_empty(p)}")
            if p is None:
                messages.error(request, f"Пара {symbol} не найдена на бирже {account.name}.")
                return redirect(f"/?account_id={account.id}")
            try:
                entry_price = Decimal(request.POST.get("entry_price"))
                stop_loss = Decimal(request.POST.get("stop_loss"))
            except (InvalidOperation, TypeError, ValueError):
                messages.error(request, "Некорректные значения цены входа или стоп-лосса.")
                return redirect(f"/?account_id={account.id}&symbol={p.symbol}")
            if entry_price <= 0 or stop_loss <= 0:
                messages.error(request, "Цена входа и стоп-лосс должны быть положительными.")
                return redirect(f"/?account_id={account.id}&symbol={p.symbol}")
            if side == 'LONG' and stop_loss >= entry_price:
                messages.error(request, "Для LONG стоп-лосс должен быть ниже цены входа.")
                return redirect(f"/?account_id={account.id}&symbol={p.symbol}")
            if side == 'SHORT' and stop_loss <= entry_price:
                messages.error(request, "Для SHORT стоп-лосс должен быть выше цены входа.")
                return redirect(f"/?account_id={account.id}&symbol={p.symbol}")
            try:
                size_usd = Decimal(request.POST.get("size_usd", "100.0"))
            except (InvalidOperation, TypeError, ValueError):
                messages.error(request, "Некорректный размер позиции.")
                return redirect(f"/?account_id={account.id}&symbol={p.symbol}")
            if size_usd <= 0:
                messages.error(request, "Размер позиции должен быть положительным.")
                return redirect(f"/?account_id={account.id}&symbol={p.symbol}")

            take_profit = None
            raw_tp = request.POST.get("take_profit", "").strip()
            if raw_tp:
                try:
                    take_profit = Decimal(raw_tp)
                except (InvalidOperation, TypeError, ValueError):
                    messages.error(request, "Некорректное значение тейк-профита.")
                    return redirect(f"/?account_id={account.id}&symbol={p.symbol}")
                if take_profit <= 0:
                    messages.error(request, "Тейк-профит должен быть положительным.")
                    return redirect(f"/?account_id={account.id}&symbol={p.symbol}")
                if side == 'LONG' and take_profit <= entry_price:
                    messages.error(request, "Для LONG тейк-профит должен быть выше цены входа.")
                    return redirect(f"/?account_id={account.id}&symbol={p.symbol}")
                if side == 'SHORT' and take_profit >= entry_price:
                    messages.error(request, "Для SHORT тейк-профит должен быть ниже цены входа.")
                    return redirect(f"/?account_id={account.id}&symbol={p.symbol}")

            # Режим исполнения зависит от глобальных настроек, профиля и ResearchGate.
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
            return redirect(f"/?account_id={account.id}&symbol={_pair_or_empty(p)}")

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

    # Анализ стратегии и LLM (строго по текущей паре и бирже)
    signal = {"action": "HOLD", "reason": "Нет пары"}
    verdict = None
    if pair:
        strategy = FundingOISqueezeStrategy.from_db(pair.symbol, account=account)
        signal = strategy.analyze(pair.symbol, account=account)
        if signal.get('action') != 'HOLD':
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
        'latest_backtest': BacktestResult.objects.filter(pair=pair).order_by('-created_at').first() if pair else None,
        'exchange_health': [ExchangeHealth.summary(acc) for acc in accounts],
    }
    return render(request, 'dashboard.html', context)


@login_required
def api_markets_view(request):
    """Поиск реально торгуемых символов биржи для автодополнения."""
    accounts = ExchangeAccount.objects.filter(user=request.user).order_by('id')
    account_id = request.GET.get('account_id')
    account = accounts.filter(id=account_id).first() if account_id else accounts.first()
    if not account:
        return JsonResponse({'markets': [], 'error': 'Нет биржевого аккаунта'}, status=404)
    query = request.GET.get('q', '')
    try:
        collector = CryptoCollector(account.exchange_id, account)
        markets = collector.fetch_markets(search=query, limit=30)
        return JsonResponse({'markets': markets, 'exchange': account.exchange_id})
    except Exception as e:
        return JsonResponse({'markets': [], 'error': str(e)}, status=502)


@login_required
def carry_radar_view(request):
    """Carry Radar: net APR после комиссий и деления капитала spot/perp."""
    accounts = ExchangeAccount.objects.filter(user=request.user).order_by('id')
    account_id = request.GET.get('account_id')
    account = accounts.filter(id=account_id).first() if account_id else accounts.first()
    if account is None:
        account = accounts.first()

    settings = SystemGlobalSettings.get_settings()
    min_net = float(settings.carry_min_net_apr_pct)
    results = []
    if account:
        if request.method == 'POST' and request.POST.get('action') == 'refresh_carry':
            messages.info(request, "Carry Radar обновлён по последним данным.")
        results = CarryAnalyzer.scan(
            account, min_net_apr_pct=min_net, save=True,
        )

    context = {
        'nav_active': 'carry',
        'accounts': accounts,
        'account': account,
        'results': results,
        'min_net_apr': min_net,
        'actionable_count': sum(1 for r in results if r.get('is_actionable')),
        'settings': settings,
    }
    return render(request, 'carry_radar.html', context)


@login_required
def research_view(request):
    """История walk-forward бэктестов и управление research gate."""
    accounts = ExchangeAccount.objects.filter(user=request.user).order_by('id')
    account_id = request.GET.get('account_id')
    account = accounts.filter(id=account_id).first() if account_id else accounts.first()
    pairs_qs = TradingPair.objects.filter(exchange=account).order_by('symbol') if account else TradingPair.objects.none()
    clean_pair_ids = [
        p.id for p in pairs_qs
        if '-' not in p.symbol and p.symbol.count('/') == 1
    ]
    pairs = pairs_qs.filter(id__in=clean_pair_ids) if clean_pair_ids else pairs_qs
    selected_symbol = request.GET.get('symbol')
    if selected_symbol:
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

    if request.method == 'POST' and request.POST.get('action') == 'run_backtest':
        target_symbol = request.POST.get('symbol') or (pair.symbol if pair else '')
        target_pair = pairs.filter(symbol=target_symbol).first()
        if not target_pair:
            messages.error(request, "Пара не найдена.")
        else:
            try:
                result = BacktestEngine.run_walk_forward(
                    target_pair,
                    strategy=request.POST.get('strategy', 'moderate_trend'),
                    timeframe=request.POST.get('timeframe', '1h'),
                    train_days=max(14, min(365, int(request.POST.get('train_days', 90)))),
                    test_days=max(7, min(180, int(request.POST.get('test_days', 30)))),
                    step_days=max(7, min(180, int(request.POST.get('step_days', 30)))),
                )
                if result.status == 'PASSED':
                    messages.success(request, f"OOS положительный: {result.oos_net_return_pct}% net, {result.oos_trades} сделок.")
                elif result.status == 'INSUFFICIENT':
                    messages.warning(request, f"Недостаточно данных: {result.failure_reason}")
                else:
                    messages.warning(request, f"OOS отрицательный: {result.oos_net_return_pct}% net. LIVE заблокирован.")
            except Exception as e:
                messages.error(request, f"Ошибка бэктеста: {e}")
        return redirect(f"/research/?account_id={account.id}&symbol={target_symbol}" if account else "/research/")

    results = BacktestResult.objects.select_related('pair').order_by('-created_at')[:50]
    if account:
        results = BacktestResult.objects.filter(pair__exchange=account).select_related('pair').order_by('-created_at')[:50]

    context = {
        'nav_active': 'research',
        'accounts': accounts,
        'account': account,
        'pairs': pairs,
        'pair': pair,
        'results': results,
        'settings': SystemGlobalSettings.get_settings(),
        'gate': ResearchGate.status_for_pair(
            pair,
            strategy=ResearchGate.strategy_for_mode(
                SystemGlobalSettings.get_settings().strategy_mode,
            ),
        ) if pair else None,
    }
    return render(request, 'research.html', context)


def _annotate_proposal(proposal: TradeProposal) -> dict:
    sig = proposal.signal if isinstance(proposal.signal, dict) else {}
    entry = float(proposal.entry_price)
    stop = float(proposal.stop_loss_price)
    step_r = float(sig.get('step_r') or 1.0)
    ladder = sig.get('trailing_ladder') or build_trailing_ladder(
        proposal.side, entry, stop, step_r=step_r,
    )
    stop_pct = sig.get('stop_pct')
    if stop_pct is None and entry > 0:
        stop_pct = round(abs(entry - stop) / entry * 100.0, 2)
    qty = sig.get('qty')
    if not qty and entry > 0 and proposal.size_usd > 0:
        qty = str((proposal.size_usd / proposal.entry_price).quantize(Decimal('0.000001')))
    return {
        'obj': proposal,
        'strategy': sig.get('strategy') or 'triple_supertrend',
        'timeframe': sig.get('timeframe') or '4h',
        'step_r': step_r,
        'stop_pct': stop_pct,
        'qty': qty or '0',
        'ladder': ladder,
        'influencer_summary': sig.get('influencer_summary') or '',
        'influencer_bias': sig.get('influencer_bias') or '',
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
    return {
        'obj': pos,
        'notional_usd': notional_usd,
        'r_multiple': round(r_multiple, 2),
        'step_r': step_r,
        'ladder': ladder,
        'next_step': next_step,
        'stop_status': stop_status,
        'initial_stop': pos.initial_stop_price or pos.stop_loss_price,
    }


@login_required
def signals_desk_view(request):
    """
    Пульт ручных сигналов (без API-ключей биржи):
    - работает на публичных свечах 4h + публичных ценах;
    - формирует готовые карточки сигналов Triple SuperTrend 4h с риск-сайзингом и лесенкой стопов;
    - сопровождает открытые ручные позиции (MANUAL) со ступенчатым трейлингом и алертами в Telegram;
    - показывает свежий контекст роликов @crypto_frontman.
    """
    global_settings = SystemGlobalSettings.get_settings()
    risk_policy = RiskManager.get_active_policy()

    accounts = ExchangeAccount.objects.filter(user=request.user).order_by('id')
    if not accounts.exists():
        ExchangeAccount.objects.create(
            user=request.user, name="Bybit Futures (Сигналы)",
            exchange_id='bybit', balance_usdt=Decimal('1000.0'), is_testnet=False,
        )
        accounts = ExchangeAccount.objects.filter(user=request.user).order_by('id')

    account_id = request.GET.get('account_id') or request.POST.get('account_id')
    account = accounts.filter(id=account_id).first() if account_id else accounts.first()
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

    redirect_url = f"/signals/?account_id={account.id}"

    if request.method == 'POST':
        action = request.POST.get('action', '').strip()

        if action == 'enable_signals_mode':
            global_settings.execution_mode = 'SIGNALS'
            global_settings.strategy_mode = 'TRIPLE_SUPERTREND'
            global_settings.save(update_fields=['execution_mode', 'strategy_mode'])
            messages.success(
                request,
                "Режим сигналов (SIGNALS) и стратегия Triple SuperTrend 4h включены. API-ключи биржи не требуются.",
            )
            return redirect(redirect_url)

        if action == 'save_telegram':
            raw_token = request.POST.get('telegram_bot_token', '').strip()
            chat_id = request.POST.get('telegram_chat_id', '').strip()
            enabled = request.POST.get('telegram_alerts_enabled') in ('on', 'true', '1')
            update_fields = ['telegram_chat_id', 'telegram_alerts_enabled']
            if raw_token:
                global_settings.telegram_bot_token = raw_token
                update_fields.append('telegram_bot_token')
            global_settings.telegram_chat_id = chat_id
            global_settings.telegram_alerts_enabled = enabled
            global_settings.save(update_fields=update_fields)
            messages.success(request, "Настройки Telegram-бота сохранены.")
            return redirect(redirect_url)

        if action == 'test_telegram':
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
            return redirect(redirect_url)

        if action == 'update_manual_deposit':
            try:
                deposit = Decimal(request.POST.get('balance_usdt', '').replace(',', '.'))
                risk_pct = Decimal(request.POST.get('max_risk_per_trade_pct', '').replace(',', '.'))
            except (InvalidOperation, TypeError, ValueError):
                messages.error(request, "Некорректные числа для депозита или риска на сделку.")
                return redirect(redirect_url)
            if deposit <= 0:
                messages.error(request, "Депозит должен быть больше 0.")
                return redirect(redirect_url)
            if risk_pct < Decimal('0.1') or risk_pct > Decimal('10.0'):
                messages.error(request, "Риск на сделку должен быть в диапазоне от 0.1% до 10%.")
                return redirect(redirect_url)
            account.balance_usdt = deposit.quantize(Decimal('0.01'))
            account.save(update_fields=['balance_usdt'])
            risk_policy.max_risk_per_trade_pct = risk_pct.quantize(Decimal('0.01'))
            risk_policy.save(update_fields=['max_risk_per_trade_pct'])
            messages.success(
                request,
                f"Обновлено: депозит ${account.balance_usdt}, риск на сделку {risk_policy.max_risk_per_trade_pct}%.",
            )
            return redirect(redirect_url)

        if action == 'scan_now':
            influencer_ctx = InfluencerContextService.get_recent_context(limit=10)
            strategy = TripleSuperTrendStrategy()
            current_prices = {}
            scanned = 0
            created = 0
            errors = []
            try:
                collector = CryptoCollector(account.exchange_id, account)
                for p in pairs:
                    try:
                        metric = collector.fetch_and_save_derivatives(p.symbol, account)
                        collector.fetch_and_save_candles(p.symbol, '4h', 260, account=account)
                        scanned += 1
                        if metric and metric.mark_price:
                            current_prices[p.symbol] = metric.mark_price
                        sig = strategy.analyze(p.symbol, account=account)
                        if sig.get('action') in ('LONG', 'SHORT'):
                            already_open = Position.objects.filter(
                                account=account, pair=p, status='OPEN',
                            ).exists()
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
                    except Exception as pair_exc:
                        errors.append(f"{p.symbol}: {pair_exc}")
                trailing_updates = []
                if current_prices:
                    trailing_updates = ExecutionEngine.update_positions_trailing(
                        account, current_prices, modes={'MANUAL'},
                    )
                summary = f"Скан завершён: проверено пар {scanned}, новых сигналов {created}"
                if trailing_updates:
                    summary += f", обновлений по открытым позициям: {len(trailing_updates)}"
                messages.success(request, summary + ".")
                if errors:
                    messages.warning(request, "Ошибки по отдельным парам: " + "; ".join(errors[:3]))
            except Exception as exc:
                messages.error(request, f"Не удалось выполнить сканирование: {exc}")
            return redirect(redirect_url)

        if action in ('take_signal', 'skip_signal'):
            proposal_id = request.POST.get('proposal_id')
            with transaction.atomic():
                proposal = (
                    TradeProposal.objects.select_for_update()
                    .filter(id=proposal_id, account__user=request.user, status='PENDING')
                    .select_related('account', 'pair')
                    .first()
                )
                if proposal is None:
                    messages.warning(request, "Сигнал уже обработан или не найден.")
                    return redirect(redirect_url)

                if action == 'skip_signal':
                    proposal.status = 'REJECTED'
                    proposal.decided_at = timezone.now()
                    proposal.save(update_fields=['status', 'decided_at'])
                    messages.info(request, f"Сигнал {proposal.side} {proposal.pair.symbol} пропущен.")
                    return redirect(redirect_url)

                if proposal.expires_at <= timezone.now():
                    proposal.status = 'EXPIRED'
                    proposal.decided_at = timezone.now()
                    proposal.save(update_fields=['status', 'decided_at'])
                    messages.warning(request, "Срок действия сигнала истёк — дождитесь следующей 4h свечи.")
                    return redirect(redirect_url)

                try:
                    raw_entry = request.POST.get('actual_entry_price', '').strip().replace(',', '.')
                    raw_stop = request.POST.get('actual_stop_loss', '').strip().replace(',', '.')
                    raw_size = request.POST.get('actual_size_usd', '').strip().replace(',', '.')
                    entry = Decimal(raw_entry) if raw_entry else proposal.entry_price
                    stop = Decimal(raw_stop) if raw_stop else proposal.stop_loss_price
                    size_usd = Decimal(raw_size) if raw_size else proposal.size_usd
                except (InvalidOperation, TypeError, ValueError):
                    messages.error(request, "Некорректные значения цены входа, стопа или объёма.")
                    return redirect(redirect_url)

                if entry <= 0 or stop <= 0 or size_usd <= 0:
                    messages.error(request, "Цена входа, стоп и объём должны быть больше нуля.")
                    return redirect(redirect_url)
                if proposal.side == 'LONG' and stop >= entry:
                    messages.error(request, "Для LONG стоп-лосс должен быть ниже цены входа.")
                    return redirect(redirect_url)
                if proposal.side == 'SHORT' and stop <= entry:
                    messages.error(request, "Для SHORT стоп-лосс должен быть выше цены входа.")
                    return redirect(redirect_url)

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
                    )
                    proposal.status = 'CONFIRMED'
                    proposal.decided_at = timezone.now()
                    proposal.save(update_fields=['status', 'decided_at'])
                    messages.success(
                        request,
                        f"Сделка взята на сопровождение: {pos.side} {pos.pair.symbol} @ ${pos.entry_price}, "
                        f"стоп ${pos.stop_loss_price} (лесенка {step_r:g}R).",
                    )
                except Exception as exc:
                    messages.error(request, f"Не удалось взять сделку: {exc}")
                return redirect(redirect_url)

        if action == 'close_manual':
            pos_id = request.POST.get('position_id')
            pos = Position.objects.filter(
                id=pos_id, account__user=request.user, mode='MANUAL', status='OPEN',
            ).select_related('pair', 'account').first()
            if pos is None:
                messages.warning(request, "Открытая ручная позиция не найдена.")
                return redirect(redirect_url)
            raw_exit = request.POST.get('actual_exit_price', '').strip().replace(',', '.')
            exit_price = None
            if raw_exit:
                try:
                    exit_price = Decimal(raw_exit)
                except (InvalidOperation, TypeError, ValueError):
                    messages.error(request, "Некорректная цена закрытия.")
                    return redirect(redirect_url)
                if exit_price <= 0:
                    messages.error(request, "Цена закрытия должна быть больше нуля.")
                    return redirect(redirect_url)
            try:
                closed_at = ExecutionEngine.close_manual_position(pos, exit_price=exit_price)
                messages.success(
                    request,
                    f"Позиция {pos.side} {pos.pair.symbol} закрыта в журнале по ${closed_at} "
                    f"(PnL: ${pos.realized_pnl}).",
                )
            except Exception as exc:
                messages.error(request, f"Ошибка закрытия позиции: {exc}")
            return redirect(redirect_url)

        if action == 'create_manual_position':
            symbol = request.POST.get('symbol', '').strip()
            side = request.POST.get('side', '').strip().upper()
            p = pairs.filter(symbol=symbol).first()
            if p is None or side not in ('LONG', 'SHORT'):
                messages.error(request, "Выберите пару и направление (LONG / SHORT).")
                return redirect(redirect_url)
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
                return redirect(redirect_url)
            if entry <= 0 or stop <= 0 or size_usd <= 0:
                messages.error(request, "Цена входа, стоп и объём должны быть больше нуля.")
                return redirect(redirect_url)
            if side == 'LONG' and stop >= entry:
                messages.error(request, "Для LONG стоп должен быть ниже входа.")
                return redirect(redirect_url)
            if side == 'SHORT' and stop <= entry:
                messages.error(request, "Для SHORT стоп должен быть выше входа.")
                return redirect(redirect_url)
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
            return redirect(redirect_url)

    # ---------- GET: сборка данных для Пульта Сигналов (без сетевых вызовов) ----------
    now = timezone.now()
    TradeProposal.objects.filter(
        account=account, status='PENDING', expires_at__lte=now,
    ).update(status='EXPIRED', decided_at=now)

    raw_proposals = (
        TradeProposal.objects.filter(
            account=account, account__user=request.user, status='PENDING', expires_at__gt=now,
        )
        .select_related('pair')
        .order_by('-created_at')
    )
    pending_proposals = [_annotate_proposal(prop) for prop in raw_proposals]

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
    closed_manual_pnl = sum(
        (Decimal(str(p.realized_pnl or 0)) for p in closed_manual_positions),
        Decimal('0'),
    )

    from apps.strategies.resolver import evaluate_active_strategy

    live_scans = []
    for p in pairs:
        scan = evaluate_active_strategy(p, account, global_settings)
        metric = DerivativesMetric.objects.filter(pair=p).order_by('-timestamp').first()
        live_scans.append({
            'pair': p,
            'scan': scan,
            'mark_price': metric.mark_price if metric else None,
            'funding_pct': float(metric.funding_rate * 100) if metric and metric.funding_rate is not None else None,
            'updated_at': metric.timestamp if metric else None,
        })

    influencer_ctx = InfluencerContextService.get_recent_context(limit=15)
    heartbeat = SystemHeartbeat.objects.filter(name='market_data_scheduler').first()

    context = {
        'nav_active': 'signals',
        'accounts': accounts,
        'account': account,
        'pairs': pairs,
        'global_settings': global_settings,
        'risk_policy': risk_policy,
        'pending_proposals': pending_proposals,
        'manual_positions': manual_positions,
        'closed_manual_positions': closed_manual_positions,
        'closed_manual_pnl': closed_manual_pnl.quantize(Decimal('0.01')),
        'live_scans': live_scans,
        'influencer_ctx': influencer_ctx,
        'heartbeat': heartbeat,
    }
    return render(request, 'signals_desk.html', context)

