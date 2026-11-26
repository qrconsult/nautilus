"""
Event study: что происходит с ценой после листинга нового перпетуала.

Вопрос, на который отвечает команда: если купить инструмент через N минут
после начала торгов и продать через 15м / 1ч / 4ч / 24ч, остаётся ли
что-то после комиссий и проскальзывания?

Метод:
1. Берём все USDT-перпетуалы биржи с известным временем запуска.
2. Тянем минутные свечи от момента запуска.
3. Вход — закрытие свечи через ``--entry-delay`` минут после первой сделки
   (первая минута отбрасывается: там максимальный хаос и проскальзывание).
4. Выходы на фиксированных горизонтах, издержки вычитаются.
5. Считаем среднее, медиану, долю прибыльных.

Важное ограничение: выборка состоит из инструментов, которые живы сейчас.
Делистингованные (а это в основном неудачные листинги) в неё не попадают,
поэтому результат смещён ВВЕРХ. Если даже так выходит минус — вывод крепкий.
"""

import json
import statistics
from datetime import datetime, timezone
from pathlib import Path

import ccxt
from django.core.management.base import BaseCommand, CommandError

HORIZONS_MIN = (15, 60, 240, 1440)


class Command(BaseCommand):
    help = (
        "Event study по листингам перпетуалов: доходность после начала торгов "
        "на горизонтах 15м/1ч/4ч/24ч с учётом издержек."
    )

    def add_arguments(self, parser):
        parser.add_argument('--exchange', default='bybit')
        parser.add_argument('--since', default='2024-01-01',
                            help='Брать листинги не раньше этой даты (YYYY-MM-DD).')
        parser.add_argument('--entry-delay', type=int, default=5,
                            help='Через сколько минут после первой сделки входить (по умолчанию 5).')
        parser.add_argument('--cost-pct', type=float, default=0.14,
                            help='Издержки на круг, %% (по умолчанию 0.14 = 2x0.05 комиссия + 2x0.02 slippage).')
        parser.add_argument('--limit', type=int, default=0, help='Ограничить число событий (0 = все).')
        parser.add_argument('--json', dest='json_path', default='reports/listing_event_study.json')

    def handle(self, *args, **options):
        exchange_id = options['exchange']
        if exchange_id not in ccxt.exchanges:
            raise CommandError(f"Биржа '{exchange_id}' не найдена в CCXT.")

        since_dt = datetime.strptime(options['since'], '%Y-%m-%d').replace(tzinfo=timezone.utc)
        since_ms = int(since_dt.timestamp() * 1000)
        entry_delay = max(1, options['entry_delay'])
        cost_pct = float(options['cost_pct'])
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

        ex = getattr(ccxt, exchange_id)({
            'enableRateLimit': True,
            'options': {'defaultType': 'swap'},
        })
        self.stdout.write(f"Загружаю рынки {exchange_id}...")
        ex.load_markets()

        events = []
        for symbol, market in ex.markets.items():
            if not market.get('swap') or not market.get('active'):
                continue
            if market.get('quote') != 'USDT' or market.get('settle') != 'USDT':
                continue
            info = market.get('info') or {}
            launch = info.get('launchTime') or market.get('created')
            try:
                launch = int(launch)
            except (TypeError, ValueError):
                continue
            if launch < since_ms:
                continue
            # Нужны полные сутки после запуска.
            if now_ms - launch < (max(HORIZONS_MIN) + 60) * 60_000:
                continue
            if info.get('isPreListing'):
                continue
            events.append({'symbol': symbol, 'launch_ms': launch})

        events.sort(key=lambda e: e['launch_ms'])
        if options['limit']:
            events = events[-options['limit']:]
        self.stdout.write(f"Событий к проверке: {len(events)}")

        rows = []
        skipped = 0
        for i, event in enumerate(events, 1):
            try:
                row = self._measure(ex, event, entry_delay)
            except Exception as exc:
                self.stderr.write(self.style.WARNING(f"{event['symbol']}: {exc}"))
                skipped += 1
                continue
            if row is None:
                skipped += 1
                continue
            rows.append(row)
            if i % 25 == 0:
                self.stdout.write(f"  обработано {i}/{len(events)}...", ending='\r')

        self.stdout.write("")
        if not rows:
            self.stdout.write(self.style.WARNING("Не удалось собрать ни одного события."))
            return

        cost = cost_pct
        summary = {}
        for h in HORIZONS_MIN:
            vals = [r['returns_pct'][str(h)] - cost for r in rows if r['returns_pct'].get(str(h)) is not None]
            if not vals:
                continue
            summary[str(h)] = {
                'n': len(vals),
                'mean_pct': round(statistics.fmean(vals), 3),
                'median_pct': round(statistics.median(vals), 3),
                'win_rate_pct': round(100.0 * sum(1 for v in vals if v > 0) / len(vals), 1),
                'best_pct': round(max(vals), 2),
                'worst_pct': round(min(vals), 2),
                'stdev_pct': round(statistics.pstdev(vals), 2) if len(vals) > 1 else 0.0,
            }

        labels = {15: '15 минут', 60: '1 час', 240: '4 часа', 1440: '24 часа'}
        self.stdout.write("")
        self.stdout.write(f"После издержек {cost}% на круг, событий: {len(rows)}")
        self.stdout.write(f"{'Горизонт':<10} {'N':>5} {'Среднее':>9} {'Медиана':>9} {'Прибыльных':>11} {'Худшая':>8} {'Лучшая':>8}")
        for h in HORIZONS_MIN:
            s = summary.get(str(h))
            if not s:
                continue
            self.stdout.write(
                f"{labels[h]:<10} {s['n']:>5} {s['mean_pct']:>8.2f}% {s['median_pct']:>8.2f}% "
                f"{s['win_rate_pct']:>10.1f}% {s['worst_pct']:>7.1f}% {s['best_pct']:>7.1f}%"
            )

        best = summary.get('1440')
        if best and best['mean_pct'] > 0 and best['win_rate_pct'] > 55:
            self.stdout.write(self.style.SUCCESS(
                "На 24ч средняя доходность положительна и доля прибыльных выше 55% — гипотезу стоит копать."
            ))
        else:
            self.stdout.write(self.style.WARNING(
                "Гипотеза «купить после листинга и держать» на этих данных не подтверждается."
            ))

        self.stdout.write(f"Пропущено (нет данных/короткая история): {skipped}")

        path = Path(options['json_path'])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({
            'exchange': exchange_id,
            'since': options['since'],
            'entry_delay_min': entry_delay,
            'cost_pct_per_round_trip': cost,
            'survivorship_bias': 'только активные сейчас инструменты; делистингованные не учтены',
            'summary': summary,
            'events': rows,
        }, indent=2, ensure_ascii=False), encoding='utf-8')
        self.stdout.write(f"JSON сохранён: {path}")

    # ---------- one event ----------

    def _fetch(self, ex, symbol: str, start_ms: int, end_ms: int) -> list:
        candles = []
        cursor = start_ms
        while cursor < end_ms:
            chunk = ex.fetch_ohlcv(symbol, '1m', since=cursor, limit=1000)
            if not chunk:
                break
            candles.extend(chunk)
            last = chunk[-1][0]
            if last <= cursor:
                break
            cursor = last + 60_000
            if len(chunk) < 1000:
                break
        return [c for c in candles if start_ms - 3_600_000 <= c[0] <= end_ms]

    def _price_at(self, candles: list, ts: int):
        for c in candles:
            if c[0] >= ts:
                return c[4]
        return None

    def _measure(self, ex, event: dict, entry_delay: int):
        symbol = event['symbol']
        launch = event['launch_ms']
        start = launch - 3_600_000
        end = launch + (max(HORIZONS_MIN) + 120) * 60_000
        candles = self._fetch(ex, symbol, start, end)
        if not candles:
            return None

        # Первая свеча с реальным объёмом — это и есть старт торгов.
        first = next((c for c in candles if c[5] and c[5] > 0 and c[0] >= launch - 3_600_000), None)
        if first is None:
            return None
        first_ts = first[0]

        # Если данные начинаются заметно позже запуска, история обрезана — событие невалидно.
        if first_ts - launch > 2 * 3_600_000 or launch - first_ts > 3 * 3_600_000:
            return None

        window = [c for c in candles if c[0] >= first_ts]
        entry_ts = first_ts + entry_delay * 60_000
        entry_price = self._price_at(window, entry_ts)
        if not entry_price or entry_price <= 0:
            return None

        returns = {}
        for h in HORIZONS_MIN:
            price = self._price_at(window, entry_ts + h * 60_000)
            if price:
                returns[str(h)] = round((price / entry_price - 1.0) * 100.0, 4)

        if not returns:
            return None

        return {
            'symbol': symbol,
            'launch_utc': datetime.fromtimestamp(launch / 1000, tz=timezone.utc).isoformat(),
            'first_trade_utc': datetime.fromtimestamp(first_ts / 1000, tz=timezone.utc).isoformat(),
            'entry_price': entry_price,
            'returns_pct': returns,
        }
