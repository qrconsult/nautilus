from datetime import date, timedelta
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone

from apps.decision.models import KnowledgeChunk
from apps.market_data.models import GeopoliticalEvent, MacroSeriesPoint


class FundamentalsModelsTests(TestCase):
    def test_macro_series_point_uniqueness_and_ordering(self):
        now = timezone.now()
        obs_date = date(2026, 4, 1)
        p1 = MacroSeriesPoint.objects.create(
            series_code='DCOILWTICO',
            source='fred',
            observation_date=obs_date,
            published_at=now - timedelta(hours=2),
            value=Decimal('72.345000'),
        )
        MacroSeriesPoint.objects.create(
            series_code='DCOILWTICO',
            source='fred',
            observation_date=obs_date + timedelta(days=1),
            published_at=now + timedelta(hours=2),
            value=Decimal('73.100000'),
        )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                MacroSeriesPoint.objects.create(
                    series_code='DCOILWTICO',
                    source='fred',
                    observation_date=obs_date,
                    published_at=now,
                    value=Decimal('74.000000'),
                )

        visible = list(
            MacroSeriesPoint.objects.filter(
                series_code='DCOILWTICO',
                published_at__lte=now,
            ).order_by('published_at')
        )
        self.assertEqual(visible, [p1])

    def test_geopolitical_event_external_id_unique(self):
        now = timezone.now()
        GeopoliticalEvent.objects.create(
            external_id='gdelt-20260401-001',
            source='gdelt',
            event_date=date(2026, 4, 1),
            published_at=now,
            region='middle_east',
            topic='oil_energy',
            title='Strait transit alert',
            summary='Shipping traffic disrupted.',
            severity=4,
            tone=-5.2,
            fatalities=0,
            url='https://example.com/event/1',
        )

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                GeopoliticalEvent.objects.create(
                    external_id='gdelt-20260401-001',
                    source='gdelt',
                    event_date=date(2026, 4, 1),
                    published_at=now,
                    title='Duplicate external id',
                )

    def test_knowledge_chunk_blob_roundtrip(self):
        now = timezone.now()
        raw_blob = bytes(range(256)) + b'\x00\xff\x7f\x80'
        chunk = KnowledgeChunk.objects.create(
            doc_id='macro-digest-2026-04-01',
            chunk_index=0,
            source='fred',
            category='macro',
            title='WTI & Yields',
            text='Oil climbed while 10Y yields remained elevated.',
            url='https://example.com/macro/1',
            published_at=now,
            user_id=42,
            content_hash='a' * 64,
            embedding_model='text-embedding-3-small',
            embedding_dim=1536,
            embedding_blob=raw_blob,
        )
        reloaded = KnowledgeChunk.objects.get(pk=chunk.pk)
        self.assertEqual(bytes(reloaded.embedding_blob), raw_blob)

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                KnowledgeChunk.objects.create(
                    doc_id='macro-digest-2026-04-01',
                    chunk_index=0,
                    source='fred',
                    category='macro',
                    text='Duplicate chunk index',
                    content_hash='b' * 64,
                )
