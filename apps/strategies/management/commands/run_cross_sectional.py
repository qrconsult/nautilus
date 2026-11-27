from django.core.management.base import BaseCommand
from django.db.models import Count

from apps.exchanges.models import TradingPair
from apps.strategies.cross_sectional import CrossSectionalMomentumEngine


class Command(BaseCommand):
    help = "Портфельный бэктест и текущий рейтинг кросс-секционного моментума (Long Top-K / Short Bottom-K)"

    def add_arguments(self, parser):
        parser.add_argument('--timeframe', default='1d', choices=['4h', '12h', '1d'])
        parser.add_argument('--lookback', type=int, default=14, help="Окно моментума в барах")
        parser.add_argument('--rebalance', type=int, default=7, help="Период ребалансировки в барах")
        parser.add_argument('--top-k', type=int, default=3, help="Сколько монет в LONG и сколько в SHORT")
        parser.add_argument('--leverage', type=float, default=1.0, help="Суммарное плечо (1.0 = 0.5x long + 0.5x short)")
        parser.add_argument('--live-ranking', action='store_true', help="Показать текущий топ монет на последнем закрытом баре")

    def handle(self, *args, **options):
        tf = options['timeframe']
        candidates = (
            TradingPair.objects
            .filter(exchange__name__startswith='Research')
            .annotate(c=Count('candles'))
            .filter(c__gte=200)
            .order_by('symbol', '-c')
        )
        by_sym = {}
        for p in candidates:
            if p.symbol not in by_sym:
                by_sym[p.symbol] = p
        pairs = [by_sym[s] for s in sorted(by_sym)]

        universe = CrossSectionalMomentumEngine.load_universe(pairs, timeframe=tf, min_bars=60)
        self.stdout.write(
            f"Cross-Sectional Momentum: {len(universe)} монет [{tf}], "
            f"lookback={options['lookback']}, rebalance={options['rebalance']}, top_k={options['top_k']}"
        )
        res = CrossSectionalMomentumEngine.simulate(
            universe,
            lookback_bars=options['lookback'],
            rebalance_bars=options['rebalance'],
            top_k=options['top_k'],
            gross_leverage=options['leverage'],
        )
        m = res.get('metrics') or {}
        if not m:
            self.stdout.write(self.style.WARNING("Недостаточно данных для симуляции."))
            return

        style = self.style.SUCCESS if m['net_return_pct'] > 0 else self.style.WARNING
        self.stdout.write(style(
            f"Итог ({m['periods']} ребалансировок): Net={m['net_return_pct']:+.2f}% | "
            f"Max DD={m['max_drawdown_pct']:.2f}% | Sharpe={m['sharpe']:.2f} | "
            f"WinRate={m['win_rate_pct']:.1f}% | Corr BTC={m['btc_correlation']} | "
            f"Fees=${m['fees_paid_usd']:.0f} | Funding=${m['funding_net_usd']:+.0f}"
        ))

        if options['live_ranking'] and universe:
            latest_ts = max(ser.ts[-1] for ser in universe.values())
            ranked = CrossSectionalMomentumEngine.rank_at_timestamp(
                universe, latest_ts, lookback_bars=options['lookback'],
            )
            self.stdout.write(f"\nТекущий рейтинг на {latest_ts}:")
            self.stdout.write("  LONG кандидаты:  " + ", ".join(f"{r['symbol']} ({r['return_pct']:+.1f}%)" for r in ranked[:options['top_k']]))
            self.stdout.write("  SHORT кандидаты: " + ", ".join(f"{r['symbol']} ({r['return_pct']:+.1f}%)" for r in ranked[-options['top_k']:]))
