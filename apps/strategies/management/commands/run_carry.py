from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.carry_execution import CarryEngine, CarryError
from apps.strategies.models import CarryPosition


class Command(BaseCommand):
    help = (
        "Conditional carry (Path 2): PAPER + LIVE spot+perp paired-leg executor. "
        "LIVE требует PathConfig(CARRY).live_ready=True, API-ключи и LIVE_TRADING_CONFIRM=YES для реальных денег."
    )

    def add_arguments(self, parser):
        parser.add_argument('--account', type=int, required=True, help='ExchangeAccount id')
        parser.add_argument(
            '--action', choices=['status', 'open', 'mark', 'close', 'reconcile'],
            default='status', help='What to do (default: status)',
        )
        parser.add_argument(
            '--mode', choices=['paper', 'live'],
            default='paper', help='Execution mode for --action open (default: paper)',
        )
        parser.add_argument(
            '--pair', default='', help='Symbol, e.g. BTC/USDT:USDT. Empty = all BTC/ETH.',
        )
        parser.add_argument(
            '--capital-pct', type=float, default=10.0,
            help='Capital budget for the carry path, percent of account balance.',
        )
        parser.add_argument(
            '--reason', default='manual', help='Close reason (for --action close).',
        )

    def handle(self, *args, **options):
        account = ExchangeAccount.objects.filter(pk=options['account']).first()
        if account is None:
            raise CommandError(f"Аккаунт id={options['account']} не найден.")
        if not account.is_active:
            raise CommandError(f"Аккаунт '{account.name}' выключен (is_active=False).")

        pair = None
        if options['pair']:
            pair = TradingPair.objects.filter(
                exchange=account, symbol=options['pair'],
            ).first()
            if pair is None:
                raise CommandError(
                    f"Пара {options['pair']} не найдена у аккаунта '{account.name}'."
                )

        action = options['action']
        mode = str(options['mode']).upper()
        if action == 'status':
            return self._status(account)
        if action == 'open':
            return self._open(account, pair, Decimal(str(options['capital_pct'])), mode=mode)
        if action == 'mark':
            return self._mark(account)
        if action == 'close':
            return self._close(account, pair, options['reason'])
        if action == 'reconcile':
            return self._reconcile(account)
        raise CommandError(f"Неизвестное действие: {action}")

    def _status(self, account):
        positions = CarryPosition.objects.filter(account=account).order_by('-opened_at')[:20]
        if not positions:
            self.stdout.write("Carry-позиций нет.")
            return
        for pos in positions:
            note = f" note={pos.reconciliation_note}" if pos.reconciliation_note else ""
            orders = ""
            if pos.mode == 'LIVE':
                orders = f" orders=({pos.spot_entry_order_id or '-'}/{pos.perp_entry_order_id or '-'})"
            self.stdout.write(
                f"[{pos.mode}/{pos.status}] {pos.pair.symbol} "
                f"capital=${pos.capital_usd} lev={pos.leverage}x "
                f"basis={pos.current_basis_pct}% funding=${pos.funding_received} "
                f"uPnL=${pos.unrealized_pnl} rPnL=${pos.realized_pnl} "
                f"opened={pos.opened_at:%Y-%m-%d %H:%M}{orders}{note}"
            )

    def _open(self, account, pair, capital_pct, mode='PAPER'):
        if pair is not None:
            try:
                pos = CarryEngine.open(
                    account, pair, capital_pct=capital_pct, mode=mode,
                )
            except CarryError as exc:
                raise CommandError(str(exc))
            self.stdout.write(self.style.SUCCESS(
                f"Carry {pos.mode} открыт [{pos.status}]: {pos.pair.symbol}, "
                f"capital ${pos.capital_usd}, leverage {pos.leverage}x, "
                f"spot {pos.spot_qty} @ {pos.spot_entry_price}, "
                f"perp {pos.perp_qty} @ {pos.perp_entry_price}, "
                f"basis {pos.entry_basis_pct}%."
            ))
            return

        report = CarryEngine.manage_account(
            account, allow_open=True, capital_pct=capital_pct, mode=mode,
        )
        for update in report.get('updates', []):
            self.stdout.write(f"  {update}")
        for error in report.get('errors', []):
            self.stderr.write(self.style.ERROR(f"  {error}"))
        self.stdout.write(self.style.SUCCESS(
            f"Carry [{mode}]: opened {report.get('opened', 0)}, "
            f"marked {report.get('updated', 0)}, errors {len(report.get('errors', []))}."
        ))

    def _mark(self, account):
        report = CarryEngine.manage_account(account, allow_open=False)
        for update in report.get('updates', []):
            self.stdout.write(f"  {update}")
        for error in report.get('errors', []):
            self.stderr.write(self.style.ERROR(f"  {error}"))
        self.stdout.write(
            f"Carry marked {report.get('updated', 0)}, "
            f"errors {len(report.get('errors', []))}."
        )

    def _close(self, account, pair, reason):
        if pair is not None:
            result = {'closed': 0, 'errors': []}
            for pos in CarryPosition.objects.filter(
                account=account, pair=pair, status='OPEN',
            ):
                try:
                    CarryEngine.close_position(pos, reason=reason)
                    result['closed'] += 1
                except Exception as exc:
                    result['errors'].append(f"{pos.pair.symbol}: {exc}")
        else:
            result = CarryEngine.close_all(account, reason=reason)
        for error in result.get('errors', []):
            self.stderr.write(self.style.ERROR(f"  {error}"))
        self.stdout.write(self.style.SUCCESS(
            f"Carry closed {result.get('closed', 0)}."
        ))

    def _reconcile(self, account):
        report = CarryEngine.reconcile_live_positions(account)
        for msg in report.get('skipped', []):
            self.stdout.write(f"  [SKIP] {msg}")
        for msg in report.get('unhedged', []):
            self.stderr.write(self.style.ERROR(f"  [UNHEDGED] {msg}"))
        for err in report.get('errors', []):
            self.stderr.write(self.style.ERROR(f"  [ERROR] {err}"))
        self.stdout.write(self.style.SUCCESS(
            f"Carry LIVE reconcile: verified={report['verified']}, "
            f"unhedged={len(report['unhedged'])}, skipped={len(report['skipped'])}, "
            f"errors={len(report['errors'])}."
        ))
