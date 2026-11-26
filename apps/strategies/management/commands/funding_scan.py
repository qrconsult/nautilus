"""
Скан funding по всему рынку: есть ли хоть одна пара, где кэрри
окупает издержки с запасом.

Считается в два прохода:

1. Снимок: текущая ставка funding по всем USDT-перпетуалам + оборот за 24ч.
   Быстро, но один снимок легко обманывает — ставка может быть разовой.
2. История: для лучших кандидатов тянется фактическая история расчётов
   (по умолчанию 30 дней) и считается средняя ставка, доля отрицательных
   расчётов и чистая доходность после комиссий и проскальзывания.

Никаких ключей не нужно — только публичные данные.
"""

import json
import statistics
from pathlib import Path

import ccxt
from django.core.management.base import BaseCommand, CommandError

# Те же допущения, что в CarryAnalyzer, чтобы цифры были сопоставимы.
TAKER_FEE = 0.0005
SLIPPAGE = 0.0002
REBALANCES_PER_YEAR = 12
CAPITAL_SPLIT = 0.5          # половина капитала в perp-ноге (1x)
DEFAULT_INTERVAL_HOURS = 8.0  # у Bybit базовый шаг расчёта

STABLECOIN_BASES = {
    'USDC', 'USDT', 'DAI', 'TUSD', 'FDUSD', 'USDE', 'USDD', 'PYUSD',
    'EURT', 'EUR', 'GBP',
}


class Command(BaseCommand):
    help = (
        "Скан net-carry по всему рынку Bybit: текущий снимок funding + "
        "история расчётов, чтобы понять, есть ли пара выше порога."
    )

    def add_arguments(self, parser):
        parser.add_argument('--exchange', default='bybit', help='ID биржи в CCXT (по умолчанию bybit).')
        parser.add_argument('--min-volume', type=float, default=5_000_000.0,
                            help='Минимальный оборот пары за 24ч, USDT (по умолчанию 5 млн).')
        parser.add_argument('--top', type=int, default=20,
                            help='Сколько кандидатов проверять по истории (по умолчанию 20).')
        parser.add_argument('--days', type=int, default=30,
                            help='Глубина истории funding, дней (по умолчанию 30).')
        parser.add_argument('--min-net-apr', type=float, default=5.0,
                            help='Порог чистой доходности, %% годовых (по умолчанию 5).')
        parser.add_argument('--json', dest='json_path', default='',
                            help='Сохранить результат в JSON по указанному пути.')
        parser.add_argument('--snapshot-only', action='store_true',
                            help='Только текущий снимок, без истории (быстро).')

    # ---------- helpers ----------

    def _client(self, exchange_id: str, market_type: str):
        if exchange_id not in ccxt.exchanges:
            raise CommandError(f"Биржа '{exchange_id}' не найдена в CCXT.")
        return getattr(ccxt, exchange_id)({
            'enableRateLimit': True,
            'options': {'defaultType': market_type},
        })

    @staticmethod
    def _annualize(rate: float, interval_hours: float) -> float:
        periods = 365.0 * 24.0 / max(1.0, interval_hours)
        return rate * periods * 100.0

    @staticmethod
    def _net_apr(gross_apr_pct: float) -> float:
        round_trip = 2.0 * (TAKER_FEE + SLIPPAGE) * 100.0
        fee_drag = round_trip * REBALANCES_PER_YEAR
        return gross_apr_pct * CAPITAL_SPLIT - fee_drag

    @staticmethod
    def _breakeven_days(gross_apr_pct: float):
        gross_daily = gross_apr_pct * CAPITAL_SPLIT / 365.0
        if gross_daily <= 0:
            return None
        round_trip = 2.0 * (TAKER_FEE + SLIPPAGE) * 100.0
        return round_trip / gross_daily

    # ---------- main ----------

    def handle(self, *args, **options):
        exchange_id = options['exchange']
        min_volume = options['min_volume']
        top_n = max(1, options['top'])
        days = max(1, options['days'])
        threshold = options['min_net_apr']

        swap = self._client(exchange_id, 'swap')
        spot = self._client(exchange_id, 'spot')

        self.stdout.write(f"Загружаю рынки {exchange_id}...")
        swap.load_markets()
        spot.load_markets()

        spot_pairs = {
            sym for sym, m in spot.markets.items()
            if m.get('spot') and m.get('active') and m.get('quote') == 'USDT'
        }

        self.stdout.write("Тяну обороты и ставки funding...")
        tickers = swap.fetch_tickers()
        funding = swap.fetch_funding_rates()

        candidates = []
        skipped_no_spot = 0
        skipped_volume = 0

        for symbol, market in swap.markets.items():
            if not market.get('swap') or not market.get('active'):
                continue
            if market.get('quote') != 'USDT' or market.get('settle') != 'USDT':
                continue
            base = market.get('base') or ''
            if base in STABLECOIN_BASES:
                continue

            rate_obj = funding.get(symbol)
            if not rate_obj:
                continue
            rate = rate_obj.get('fundingRate')
            if rate is None:
                continue

            ticker = tickers.get(symbol) or {}
            turnover = ticker.get('quoteVolume')
            if turnover is None:
                turnover = float((ticker.get('info') or {}).get('turnover24h') or 0)
            turnover = float(turnover or 0)
            if turnover < min_volume:
                skipped_volume += 1
                continue

            base_spot = f"{base}/USDT"
            if base_spot not in spot_pairs:
                skipped_no_spot += 1
                continue

            candidates.append({
                'symbol': symbol,
                'base': base,
                'turnover_usd': turnover,
                'funding_rate': float(rate),
                'snapshot_apr_pct': round(self._annualize(float(rate), DEFAULT_INTERVAL_HOURS), 2),
            })

        self.stdout.write(
            f"Пар после фильтра объёма и наличия спота: {len(candidates)} "
            f"(отброшено по объёму: {skipped_volume}, без спота: {skipped_no_spot})"
        )
        if not candidates:
            self.stdout.write(self.style.WARNING("Ничего не прошло фильтр."))
            return

        candidates.sort(key=lambda c: c['snapshot_apr_pct'], reverse=True)

        if options['snapshot_only']:
            for row in candidates[:top_n]:
                self.stdout.write(
                    f"{row['symbol']:<28} объём ${row['turnover_usd']/1e6:>8.1f}M "
                    f"ставка {row['funding_rate']*100:>7.4f}% "
                    f"APR(снимок) {row['snapshot_apr_pct']:>8.2f}%"
                )
            return

        results = []
        for row in candidates[:top_n]:
            enriched = self._with_history(swap, row, days)
            if enriched:
                results.append(enriched)

        results.sort(key=lambda r: r['net_apr_pct'], reverse=True)

        for row in results:
            marker = "✅" if row['net_apr_pct'] >= threshold else "  "
            breakeven = row.get('breakeven_days')
            breakeven_txt = f"{breakeven:.1f}д" if breakeven is not None else "—"
            self.stdout.write(
                f"{marker} {row['symbol']:<24} "
                f"об.${row['turnover_usd']/1e6:>7.1f}M "
                f"снимок {row['snapshot_apr_pct']:>8.2f}% "
                f"{days}д сред {row['avg_apr_pct']:>8.2f}% "
                f"минус {row['negative_share_pct']:>5.1f}% "
                f"чистыми {row['net_apr_pct']:>8.2f}% "
                f"окупаемость {breakeven_txt}"
            )

        passed = [r for r in results if r['net_apr_pct'] >= threshold]
        self.stdout.write("")
        if passed:
            self.stdout.write(self.style.SUCCESS(
                f"Выше порога {threshold}%: {len(passed)} из {len(results)} — {', '.join(r['symbol'] for r in passed)}"
            ))
        else:
            self.stdout.write(self.style.WARNING(
                f"Ни одна из {len(results)} проверенных пар не даёт {threshold}% годовых чистыми."
            ))

        best = results[0] if results else None
        if best:
            self.stdout.write(
                f"Лучшая: {best['symbol']} — {best['net_apr_pct']:.2f}% чистыми "
                f"(средний funding за {days}д: {best['avg_apr_pct']:.2f}%, "
                f"отрицательных расчётов {best['negative_share_pct']:.1f}%)."
            )

        if options['json_path']:
            path = Path(options['json_path'])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({
                'exchange': exchange_id,
                'days': days,
                'min_volume_usd': min_volume,
                'threshold_pct': threshold,
                'assumptions': {
                    'taker_fee': TAKER_FEE,
                    'slippage': SLIPPAGE,
                    'rebalances_per_year': REBALANCES_PER_YEAR,
                    'capital_split_pct': CAPITAL_SPLIT * 100,
                },
                'results': results,
            }, indent=2, ensure_ascii=False), encoding='utf-8')
            self.stdout.write(f"JSON сохранён: {path}")

    def _with_history(self, swap, row: dict, days: int) -> dict | None:
        symbol = row['symbol']
        limit = min(200, max(10, days * 3))
        try:
            history = swap.fetch_funding_rate_history(symbol, limit=limit)
        except Exception as exc:
            self.stderr.write(self.style.WARNING(f"{symbol}: история недоступна ({exc})"))
            return None
        if not history:
            self.stderr.write(self.style.WARNING(f"{symbol}: история пустая"))
            return None

        points = sorted(
            (h for h in history if h.get('fundingRate') is not None),
            key=lambda h: h.get('timestamp') or 0,
        )
        if len(points) < 3:
            return None

        rates = [float(h['fundingRate']) for h in points]

        # Реальный шаг расчёта берём из истории, а не предполагаем 8ч.
        gaps = []
        for prev, cur in zip(points, points[1:]):
            if prev.get('timestamp') and cur.get('timestamp'):
                gap_h = (cur['timestamp'] - prev['timestamp']) / 3_600_000.0
                if 0 < gap_h <= 24:
                    gaps.append(gap_h)
        interval_hours = statistics.median(gaps) if gaps else DEFAULT_INTERVAL_HOURS

        span_days = 0.0
        if points[0].get('timestamp') and points[-1].get('timestamp'):
            span_days = (points[-1]['timestamp'] - points[0]['timestamp']) / 86_400_000.0

        avg_rate = statistics.fmean(rates)
        avg_apr = self._annualize(avg_rate, interval_hours)
        negative_share = 100.0 * sum(1 for r in rates if r < 0) / len(rates)

        return {
            **row,
            'interval_hours': round(interval_hours, 2),
            'samples': len(points),
            'sample_days': round(span_days, 1),
            'avg_funding_rate': avg_rate,
            'avg_apr_pct': round(avg_apr, 2),
            'negative_share_pct': round(negative_share, 1),
            'net_apr_pct': round(self._net_apr(avg_apr), 2),
            'breakeven_days': self._breakeven_days(avg_apr),
        }
