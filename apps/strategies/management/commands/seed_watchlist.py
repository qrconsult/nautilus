"""Наполнение рабочего набора связками, прошедшими массовый walk-forward.

Состав взят из docs/BACKTEST_2026-12-01.md: тренд на дневках (BTC, ETH, BNB,
DOGE только Triple SuperTrend) и сжатие волатильности на 12 часах
(DOGE, AVAX, SOL, XLM, AAVE). Повторный запуск ничего не дублирует.
"""

from django.core.management.base import BaseCommand, CommandError

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.gate import ResearchGate
from apps.strategies.models import BacktestResult, SignalPlanLink
from apps.strategies.watchlist import PLAN_STRATEGY_LABELS

# Пара, стратегия, таймфрейм, приоритет. Меньший приоритет идёт первым:
# дневные трендовые связки важнее, чем 12-часовые.
PLAN_LINKS = [
    ('BTC/USDT:USDT', 'trend_breakout', '1d', 0),
    ('BTC/USDT:USDT', 'triple_supertrend', '1d', 1),
    ('ETH/USDT:USDT', 'trend_breakout', '1d', 0),
    ('ETH/USDT:USDT', 'triple_supertrend', '1d', 1),
    ('BNB/USDT:USDT', 'trend_breakout', '1d', 0),
    ('BNB/USDT:USDT', 'triple_supertrend', '1d', 1),
    ('DOGE/USDT:USDT', 'triple_supertrend', '1d', 1),
    ('DOGE/USDT:USDT', 'volatility_squeeze', '12h', 10),
    ('AVAX/USDT:USDT', 'volatility_squeeze', '12h', 10),
    ('SOL/USDT:USDT', 'volatility_squeeze', '12h', 10),
    ('XLM/USDT:USDT', 'volatility_squeeze', '12h', 10),
    ('AAVE/USDT:USDT', 'volatility_squeeze', '12h', 10),
]


class Command(BaseCommand):
    help = "Создаёт рабочий набор связок «пара + стратегия + таймфрейм»"

    def add_arguments(self, parser):
        parser.add_argument(
            '--account', default='Research',
            help="Начало названия аккаунта, по умолчанию Research",
        )
        parser.add_argument(
            '--dry-run', action='store_true',
            help="Только показать, что будет создано",
        )

    def handle(self, *args, **options):
        prefix = str(options['account'] or '').strip()
        accounts = list(
            ExchangeAccount.objects.filter(name__startswith=prefix).order_by('id')
        )
        if not accounts:
            raise CommandError(f"Аккаунт с названием, начинающимся на «{prefix}», не найден.")

        dry_run = options['dry_run']
        created = 0
        updated = 0
        missing: list[str] = []

        for account in accounts:
            pairs = {
                pair.symbol: pair
                for pair in TradingPair.objects.filter(exchange=account)
            }
            for symbol, strategy, timeframe, priority in PLAN_LINKS:
                pair = pairs.get(symbol)
                if pair is None:
                    missing.append(symbol)
                    self.stdout.write(
                        f"Нет пары {symbol} у аккаунта {account.name}"
                    )
                    continue
                if dry_run:
                    self.stdout.write(f"создать {symbol} {strategy} {timeframe}")
                    continue
                _, was_created = SignalPlanLink.objects.update_or_create(
                    pair=pair, strategy=strategy, timeframe=timeframe,
                    defaults={'priority': priority, 'is_enabled': True},
                )
                if was_created:
                    created += 1
                else:
                    updated += 1

        if dry_run:
            self.stdout.write("Режим --dry-run: база не изменена.")
        else:
            self.stdout.write(
                f"Создано связок: {created}, обновлено: {updated}, "
                f"пропущено пар: {len(missing)}."
            )

        self._print_status(accounts)

    def _print_status(self, accounts) -> None:
        settings = SystemGlobalSettings.get_settings()
        header = (
            f"{'Пара':<18} {'Стратегия':<22} {'ТФ':<4} "
            f"{'Сделок':>7} {'PF':>6} {'Просадка':>9}  Гейт"
        )
        self.stdout.write("")
        self.stdout.write(header)
        self.stdout.write("-" * len(header))

        for account in accounts:
            pairs = {
                pair.symbol: pair
                for pair in TradingPair.objects.filter(exchange=account)
            }
            links = {
                (link.pair.symbol, link.strategy, link.timeframe): link
                for link in SignalPlanLink.objects.filter(pair__exchange=account)
            }
            # Печатаем весь план, а не только созданные строки: в --dry-run
            # связок в базе ещё нет, а статус гейта нужен до запуска.
            for symbol, strategy, timeframe, _priority in PLAN_LINKS:
                pair = pairs.get(symbol)
                label = PLAN_STRATEGY_LABELS.get(strategy, strategy)
                if pair is None:
                    self.stdout.write(
                        f"{symbol:<18} {label:<22} {timeframe:<4} "
                        f"{'-':>7} {'-':>6} {'-':>9}  нет пары"
                    )
                    continue
                result = (
                    BacktestResult.objects
                    .filter(pair=pair, strategy=strategy, timeframe=timeframe)
                    .order_by('-created_at')
                    .first()
                )
                if result is None:
                    self.stdout.write(
                        f"{symbol:<18} {label:<22} {timeframe:<4} "
                        f"{'-':>7} {'-':>6} {'-':>9}  нет бэктеста"
                    )
                    continue
                decision = ResearchGate.evaluate_result(result, settings)
                status = 'пропустит' if decision.allowed else f'блок: {decision.reason}'
                link = links.get((symbol, strategy, timeframe))
                if link is not None and not link.is_enabled:
                    status += ' (связка выключена)'
                metrics = result.metrics or {}
                pf = metrics.get('profit_factor')
                pf_text = f"{float(pf):>6.2f}" if pf is not None else f"{'-':>6}"
                self.stdout.write(
                    f"{symbol:<18} {label:<22} {timeframe:<4} "
                    f"{result.oos_trades:>7} "
                    f"{pf_text} "
                    f"{float(result.oos_max_drawdown_pct or 0):>8.1f}%  {status}"
                )
