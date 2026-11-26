"""Management command: keyless cross-exchange arbitrage + RSS news sync + Telegram alerts."""

from django.core.management.base import BaseCommand

from apps.decision.sources import KnowledgeSourcesService
from apps.decision.telegram import TelegramNotifier
from apps.strategies.arbitrage import (
    DEFAULT_ARB_EXCHANGES,
    DEFAULT_ARB_SYMBOLS,
    CrossExchangeArbitrageScanner,
)


class Command(BaseCommand):
    help = "Публичный скан межбиржевого арбитража и RSS-новостей (без API-ключей) с отправкой алертов в Telegram."

    def add_arguments(self, parser):
        parser.add_argument('--min-spread', type=float, default=0.15, help='Мин. чистый спред %, default=0.15')
        parser.add_argument('--min-apr', type=float, default=15.0, help='Мин. Net APR фандинга %, default=15.0')
        parser.add_argument('--notional', type=float, default=1000.0, help='Расчётный объём $, default=1000')
        parser.add_argument('--sync-rss', action='store_true', help='Также обновить RSS-новости')

    def handle(self, *args, **options):
        if options['sync_rss']:
            rss_res = KnowledgeSourcesService.sync_all(kinds=('rss',), limit=15)
            self.stdout.write(
                f"RSS: синхронизировано {len(rss_res['synced'])}, ошибок {len(rss_res['errors'])}"
            )

        res = CrossExchangeArbitrageScanner.scan(
            exchanges=DEFAULT_ARB_EXCHANGES,
            symbols=DEFAULT_ARB_SYMBOLS,
            notional_usd=options['notional'],
        )
        alerts = []
        for p in res['price_opportunities']:
            if p['net_spread_pct'] >= options['min_spread']:
                alerts.append(
                    f"• <b>{p['symbol']}</b>: купить {p['buy_exchange'].upper()} ({p['buy_ask']}) → "
                    f"продать {p['sell_exchange'].upper()} ({p['sell_bid']}) | чистый спред <b>{p['net_spread_pct']}%</b> "
                    f"(~${p['est_profit_usd']})"
                )
        for f in res['funding_opportunities']:
            if f['net_apr_pct'] >= options['min_apr']:
                alerts.append(
                    f"• <b>{f['symbol']} (Funding)</b>: LONG {f['long_exchange'].upper()} ({f['long_funding_pct']}%) / "
                    f"SHORT {f['short_exchange'].upper()} ({f['short_funding_pct']}%) | Net APR <b>{f['net_apr_pct']}%</b>"
                )

        if alerts:
            msg = "⚡ <b>Nautilus — Межбиржевой арбитраж</b>\n" + "\n".join(alerts[:8])
            sent = TelegramNotifier.send_message(msg)
            self.stdout.write(f"Найдено возможностей: {len(alerts)}. Telegram sent={sent}")
        else:
            self.stdout.write(
                f"Котировок проверено: {res['quotes_count']}. Возможностей выше порога не найдено."
            )
