from django.core.management.base import BaseCommand, CommandError

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.backtest import BacktestEngine
from apps.strategies.dsr import effective_dsr


class Command(BaseCommand):
    help = "Walk-forward бэктест умеренной стратегии на реальной истории"

    def add_arguments(self, parser):
        parser.add_argument('--account-id', type=int)
        parser.add_argument('--symbol', default='BTC/USDT:USDT')
        parser.add_argument('--strategy', default='moderate_trend',
                            choices=[
                                'moderate_trend',
                                'trend_breakout',
                                'funding_squeeze',
                                'wave_reversal',
                                'ema_supertrend',
                                'triple_supertrend',
                                'mean_reversion',
                                'volatility_squeeze',
                            ])
        parser.add_argument('--timeframe', default='1h', choices=['15m', '1h', '4h', '12h', '1d'])
        parser.add_argument('--train-days', type=int, default=90)
        parser.add_argument('--test-days', type=int, default=30)
        parser.add_argument('--step-days', type=int, default=30)
        parser.add_argument('--risk-pct', type=float, default=1.0)
        parser.add_argument('--max-leverage', type=float, default=3.0)
        parser.add_argument('--min-train-bars', type=int, default=None)
        parser.add_argument('--min-test-bars', type=int, default=10)

    def _resolve_pair(self, account_id, symbol):
        qs = TradingPair.objects.filter(symbol=symbol)
        if account_id:
            account = ExchangeAccount.objects.filter(id=account_id).first()
            if not account:
                raise CommandError(f"Аккаунт id={account_id} не найден")
            pair = qs.filter(exchange=account).first()
        else:
            pair = qs.filter(exchange__isnull=False).order_by('id').first()
        if not pair:
            raise CommandError(
                f"Пара {symbol} не найдена. Сначала sync_history --symbol {symbol}"
            )
        return pair

    def handle(self, *args, **options):
        pair = self._resolve_pair(options.get('account_id'), options['symbol'])
        self.stdout.write(
            f"Walk-forward: {pair.symbol} [{options['strategy']}] "
            f"train={options['train_days']}d test={options['test_days']}d step={options['step_days']}d"
        )
        result = BacktestEngine.run_walk_forward(
            pair,
            strategy=options['strategy'],
            timeframe=options['timeframe'],
            train_days=options['train_days'],
            test_days=options['test_days'],
            step_days=options['step_days'],
            risk_pct=options['risk_pct'],
            max_leverage=options['max_leverage'],
            min_train_bars=options['min_train_bars'],
            min_test_bars=options['min_test_bars'],
        )
        dsr = effective_dsr(result)
        dsr_text = f"{dsr:.4f}" if dsr is not None else "—"
        style = self.style.SUCCESS if result.status == 'PASSED' else self.style.WARNING
        self.stdout.write(style(
            f"Статус: {result.status} | OOS net={result.oos_net_return_pct}% | "
            f"DD={result.oos_max_drawdown_pct}% | Sharpe={result.oos_sharpe} | "
            f"trades={result.oos_trades} | DSR={dsr_text} | "
            f"LIVE gate={'PASS' if result.approved_for_live else 'BLOCK'}"
        ))
        if result.failure_reason:
            self.stdout.write(f"Причина: {result.failure_reason}")
        self.stdout.write(f"Результат сохранён: BacktestResult id={result.id}")
