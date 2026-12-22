from datetime import date, datetime, timezone as dt_timezone

from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError

from apps.exchanges.models import ExchangeAccount
from apps.market_data.historical_importer import (
    COIN_PRESETS,
    HistoricalDataImporter,
    normalize_base_asset,
    to_perp_symbol,
)


class Command(BaseCommand):
    help = (
        "Импорт глубокой истории свечей, funding и OI из data.binance.vision "
        "или локальных CSV/Parquet датасетов."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--source',
            default='binance-vision',
            choices=['binance-vision', 'deep-daily', 'csv', 'parquet'],
            help="Источник данных (binance-vision, deep-daily, csv, parquet)",
        )
        parser.add_argument('--account-id', type=int, help="ID существующего ExchangeAccount")
        parser.add_argument(
            '--preset',
            choices=sorted(COIN_PRESETS.keys()),
            help="Пресет монет: user_core, iso20022, all_core",
        )
        parser.add_argument(
            '--symbol',
            action='append',
            dest='symbols',
            help="Монета или пара (можно повторять): --symbol BTC --symbol XRP --symbol SOLANA",
        )
        parser.add_argument('--timeframe', default='1h', choices=['5m', '15m', '1h', '4h', '1d'])
        parser.add_argument(
            '--start',
            default=None,
            help="Начальный месяц YYYY-MM (по умолчанию 2022-01 для binance-vision, 2012-01 для deep-daily)",
        )
        parser.add_argument('--end', default='', help="Конечный месяц YYYY-MM (по умолчанию прошлый месяц)")
        parser.add_argument('--skip-funding', action='store_true', help="Не качать fundingRate")
        parser.add_argument('--skip-oi', action='store_true', help="Не качать metrics (Open Interest)")
        parser.add_argument(
            '--oi-days',
            type=int,
            default=365,
            help="Сколько последних дней OI metrics качать (0 = весь диапазон с 2021-12)",
        )
        parser.add_argument('--workers', type=int, default=6, help="Параллельных потоков скачивания")
        parser.add_argument('--file', dest='file_path', help="Путь к локальному CSV/ZIP/Parquet файлу")
        parser.add_argument(
            '--ccxt-fallback',
            default='',
            help="Если монеты нет на Binance Vision, докачать через CCXT с биржи (например: bybit)",
        )

    def _resolve_account(self, account_id: int | None, source: str) -> ExchangeAccount:
        if account_id:
            account = ExchangeAccount.objects.filter(id=account_id).first()
            if not account:
                raise CommandError(f"Аккаунт id={account_id} не найден")
            return account

        is_binance_family = source in ('binance-vision', 'deep-daily')
        name = "Research BINANCE_VISION" if is_binance_family else "Research LOCAL_DATASET"
        exchange_id = 'binance' if is_binance_family else 'bybit'
        account = ExchangeAccount.objects.filter(name=name, is_active=True).order_by('id').first()
        if account:
            return account

        owner = User.objects.filter(is_superuser=True).order_by('id').first() or User.objects.order_by('id').first()
        if not owner:
            raise CommandError("Не найден пользователь Django. Создайте superuser.")
        account = ExchangeAccount.objects.create(
            user=owner,
            name=name,
            exchange_id=exchange_id,
            is_testnet=False,
            is_active=True,
            balance_usdt=0,
        )
        self.stdout.write(self.style.WARNING(
            f"Создан keyless research-аккаунт '{account.name}' (id={account.id})."
        ))
        return account

    def _default_end_ym(self) -> str:
        now = datetime.now(tz=dt_timezone.utc)
        y, m = now.year, now.month - 1
        if m == 0:
            y -= 1
            m = 12
        return f"{y:04d}-{m:02d}"

    def handle(self, *args, **options):
        source = options['source']
        account = self._resolve_account(options.get('account_id'), source)
        importer = HistoricalDataImporter(max_workers=options['workers'])

        if source in ('csv', 'parquet'):
            file_path = options.get('file_path')
            symbols = options.get('symbols') or []
            if not file_path:
                raise CommandError("Для --source csv/parquet укажите --file <путь>")
            if not symbols:
                raise CommandError("Укажите --symbol (например --symbol BTC)")
            base = normalize_base_asset(symbols[0])
            if source == 'csv':
                res = importer.import_local_csv(account, base, file_path, timeframe=options['timeframe'])
            else:
                res = importer.import_local_parquet(account, base, file_path, timeframe=options['timeframe'])
            self.stdout.write(self.style.SUCCESS(
                f"Импорт {source.upper()} завершён: {res['symbol']} [{res['timeframe']}] — "
                f"прочитано {res['raw_rows']} строк, сохранено {res['candles']} свечей (account_id={account.id})."
            ))
            return

        # Binance Vision mode
        coins: list[str] = []
        if options.get('preset'):
            coins.extend(COIN_PRESETS[options['preset']])
        if options.get('symbols'):
            coins.extend(normalize_base_asset(s) for s in options['symbols'])
        if not coins:
            coins = list(COIN_PRESETS['all_core'])

        # Deduplicate preserving order
        seen = set()
        unique_coins = []
        for c in coins:
            if c and c not in seen:
                seen.add(c)
                unique_coins.append(c)

        if source == 'deep-daily':
            raw_start = (options.get('start') or '2012-01').strip()
            try:
                parts = [int(p) for p in raw_start.split('-')]
                start_d = date(parts[0], parts[1] if len(parts) > 1 else 1, parts[2] if len(parts) > 2 else 1)
            except (ValueError, IndexError) as exc:
                raise CommandError(f"Некорректная дата --start '{raw_start}', ожидается YYYY-MM или YYYY-MM-DD") from exc

            self.stdout.write(
                f"Импорт Deep Daily (Yahoo Finance + CoinMetrics) → account id={account.id} ({account.name})\n"
                f"Монеты ({len(unique_coins)}): {', '.join(unique_coins)} | с {start_d.isoformat()}"
            )
            total_inserted = 0
            total_skipped = 0
            for coin in unique_coins:
                res = importer.import_deep_daily_history(
                    account=account,
                    base_asset=coin,
                    start_date=start_d,
                )
                total_inserted += res['inserted']
                total_skipped += res['skipped_existing']
                self.stdout.write(
                    f"  {res['symbol']}: inserted={res['inserted']}, skipped_existing={res['skipped_existing']}, "
                    f"yahoo={res['yahoo_rows']}, coinmetrics={res['coinmetrics_rows']}, "
                    f"range={res['min_date']}..{res['max_date']}"
                )
            self.stdout.write(self.style.SUCCESS(
                f"Deep Daily готов: добавлено {total_inserted} свечей 1d, сохранено существующих={total_skipped}."
            ))
            return

        start_ym = options.get('start') or '2022-01'
        end_ym = options['end'] or self._default_end_ym()
        oi_days = options['oi_days'] if options['oi_days'] > 0 else None

        self.stdout.write(
            f"Импорт Binance Vision → account id={account.id} ({account.name})\n"
            f"Монеты ({len(unique_coins)}): {', '.join(unique_coins)}\n"
            f"Период: {start_ym} .. {end_ym} | TF={options['timeframe']} | "
            f"funding={'ON' if not options['skip_funding'] else 'OFF'} | "
            f"OI={'ON' if not options['skip_oi'] else 'OFF'}"
            + (f" (last {oi_days}d)" if (not options['skip_oi'] and oi_days) else "")
        )

        missing_on_binance: list[str] = []
        totals = {'candles': 0, 'funding': 0, 'oi': 0}

        for coin in unique_coins:
            res = importer.import_binance_vision(
                account=account,
                base_asset=coin,
                start_ym=start_ym,
                end_ym=end_ym,
                timeframe=options['timeframe'],
                include_funding=not options['skip_funding'],
                include_oi=not options['skip_oi'],
                oi_days=oi_days,
            )
            totals['candles'] += res['candles']
            totals['funding'] += res['funding']
            totals['oi'] += res['oi']
            if res['candles'] == 0:
                missing_on_binance.append(coin)
                self.stdout.write(self.style.WARNING(
                    f"  {res['symbol']}: нет архивов на Binance Vision Futures (404)."
                ))
            else:
                self.stdout.write(
                    f"  {res['symbol']}: candles={res['candles']} ({res['kline_files']}m), "
                    f"funding={res['funding']} ({res['funding_files']}m), "
                    f"oi={res['oi']} ({res['oi_files']}d)"
                )

        if missing_on_binance and options.get('ccxt_fallback'):
            fb_exchange = options['ccxt_fallback'].strip().lower()
            from apps.market_data.services import CryptoCollector

            fb_account = ExchangeAccount.objects.filter(
                name=f"Research {fb_exchange.upper()}", is_active=True
            ).first() or account
            collector = CryptoCollector(fb_exchange, fb_account)
            self.stdout.write(f"CCXT fallback ({fb_exchange}) для: {', '.join(missing_on_binance)}")
            for coin in missing_on_binance:
                sym = to_perp_symbol(coin)
                try:
                    fb_res = collector.sync_history(
                        sym, timeframe=options['timeframe'], days=365,
                        account=fb_account, skip_oi=options['skip_oi'],
                    )
                    self.stdout.write(
                        f"  [fallback {fb_exchange}] {sym}: candles={fb_res['candles']}, "
                        f"funding={fb_res['funding']}, oi={fb_res['oi']}"
                    )
                except Exception as exc:
                    self.stdout.write(self.style.WARNING(f"  [fallback {fb_exchange}] {sym}: {exc}"))
        elif missing_on_binance:
            self.stdout.write(self.style.WARNING(
                f"Не найдены на Binance Vision: {', '.join(missing_on_binance)}. "
                f"Их можно докачать с Bybit/OKX флагом --ccxt-fallback bybit."
            ))

        self.stdout.write(self.style.SUCCESS(
            f"Готово: candles={totals['candles']}, funding={totals['funding']}, oi={totals['oi']}. "
            f"Дальше: run_backtest --account-id {account.id} --symbol BTC/USDT:USDT --strategy funding_squeeze"
        ))
