import logging

from django.core.management.base import BaseCommand

from apps.market_data.fundamentals_ingestion import FundamentalIngestionService

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Синхронизировать фундаментальные макро-ряды, геополитические события и макро-RSS"

    def add_arguments(self, parser):
        parser.add_argument(
            '--backfill-days',
            type=int,
            default=1825,
            help="Глубина исторической загрузки в днях (по умолчанию 1825)",
        )
        parser.add_argument(
            '--only',
            type=str,
            default='',
            help="Список коннекторов через запятую: fred,gpr,defillama,fng,cmc_fng,gdelt,acled,rss",
        )
        parser.add_argument(
            '--reindex-rag',
            action='store_true',
            help="Переиндексировать документы RAG после синхронизации",
        )

    def handle(self, *args, **options):
        backfill_days = options['backfill_days']
        only_raw = (options.get('only') or '').strip()
        only = [item.strip().lower() for item in only_raw.split(',') if item.strip()] if only_raw else None

        summary = FundamentalIngestionService.sync_all(
            backfill_days=backfill_days,
            only=only,
        )

        for name, res in summary.get('results', {}).items():
            if isinstance(res, dict) and res.get('skipped'):
                self.stdout.write(f"  {name}: skipped (credentials not set)")
            elif isinstance(res, dict) and 'count' in res:
                self.stdout.write(f"  {name}: {res['count']} records")
            elif isinstance(res, dict) and 'synced' in res:
                self.stdout.write(f"  {name}: {len(res['synced'])} feeds synced")
            else:
                self.stdout.write(f"  {name}: ok")

        for name, err in summary.get('errors', {}).items():
            self.stderr.write(self.style.WARNING(f"  {name} error: {err}"))

        if options.get('reindex_rag'):
            try:
                from apps.decision.vector_store import index_rag_documents
            except ImportError:
                logger.info("index_rag_documents is not available yet; skipping RAG reindex.")
                self.stdout.write("  rag: skipped (index_rag_documents not yet implemented)")
            else:
                rag_res = index_rag_documents()
                self.stdout.write(f"  rag: reindexed ({rag_res})")

        self.stdout.write(
            self.style.SUCCESS(
                f"Готово: total_count={summary.get('total_count', 0)}, "
                f"errors={len(summary.get('errors', {}))}."
            )
        )
