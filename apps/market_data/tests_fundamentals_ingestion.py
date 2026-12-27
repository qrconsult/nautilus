from datetime import date, datetime, timezone
from decimal import Decimal
from io import StringIO
from unittest.mock import MagicMock, patch

import requests
from django.core.management import call_command
from django.test import TestCase
from django.test.utils import tag

from apps.decision.sources import DEFAULT_SOURCES
from apps.market_data.fundamentals_ingestion import (
    FRED_SERIES,
    FundamentalIngestionService,
    _classify_region,
)
from apps.market_data.models import GeopoliticalEvent, MacroSeriesPoint


def _mock_response(text='', json_data=None, status_code=200):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.raise_for_status = MagicMock()
    if json_data is not None:
        resp.json.return_value = json_data
    return resp


class FundamentalIngestionTests(TestCase):
    def test_fred_csv_fallback_and_cpi_publication_lag(self):
        wti_csv = (
            "observation_date,DCOILWTICO\n"
            "2026-03-31,71.25\n"
            "2026-04-01,.\n"
            "2026-04-02,73.50\n"
        )
        cpi_csv = (
            "DATE,CPIAUCSL\n"
            "2026-03-01,314.50\n"
            "2026-04-01,\n"
        )

        def fake_get(url, *args, **kwargs):
            if 'id=DCOILWTICO' in url:
                return _mock_response(text=wti_csv)
            if 'id=CPIAUCSL' in url:
                return _mock_response(text=cpi_csv)
            raise AssertionError(f"Unexpected URL: {url}")

        with patch.dict('os.environ', {'FRED_API_KEY': ''}, clear=False):
            with patch('apps.market_data.fundamentals_ingestion.requests.get', side_effect=fake_get) as mock_get:
                res = FundamentalIngestionService.sync_fred(
                    backfill_days=3650,
                    series=('DCOILWTICO', 'CPIAUCSL'),
                )
                # Idempotent second run
                res2 = FundamentalIngestionService.sync_fred(
                    backfill_days=3650,
                    series=('DCOILWTICO', 'CPIAUCSL'),
                )

        self.assertEqual(mock_get.call_count, 4)
        self.assertEqual(res['count'], 3)
        self.assertEqual(res2['count'], 3)
        self.assertEqual(MacroSeriesPoint.objects.filter(source='fred').count(), 3)

        wti_pt = MacroSeriesPoint.objects.get(series_code='DCOILWTICO', observation_date=date(2026, 4, 2))
        self.assertEqual(wti_pt.value, Decimal('73.500000'))
        self.assertEqual(wti_pt.published_at, datetime(2026, 4, 2, 23, 59, 59, tzinfo=timezone.utc))

        cpi_pt = MacroSeriesPoint.objects.get(series_code='CPIAUCSL', observation_date=date(2026, 3, 1))
        self.assertEqual(cpi_pt.value, Decimal('314.500000'))
        # Conservative +15 days publication lag for monthly CPIAUCSL
        self.assertEqual(cpi_pt.published_at, datetime(2026, 3, 16, 23, 59, 59, tzinfo=timezone.utc))

    def test_gpr_index_ingestion_parses_daily_series(self):
        gpr_csv = (
            "DAY,GPRD,GPRD_ACT,GPRD_THREAT\n"
            "20260401,142.35,120.1,160.2\n"
            "20260402,158.90,135.0,175.4\n"
            "20260403,.,100.0,100.0\n"
        )
        with patch.dict('os.environ', {'GPR_INDEX_URL': 'https://example.test/gpr.csv'}, clear=False):
            with patch(
                'apps.market_data.fundamentals_ingestion.requests.get',
                return_value=_mock_response(text=gpr_csv),
            ) as mock_get:
                res = FundamentalIngestionService.sync_gpr_index(backfill_days=3650)

        mock_get.assert_called_once()
        self.assertIn('https://example.test/gpr.csv', mock_get.call_args.args[0])
        self.assertEqual(res['count'], 2)
        pt = MacroSeriesPoint.objects.get(series_code='GPR_INDEX', observation_date=date(2026, 4, 2))
        self.assertEqual(pt.source, 'gpr')
        self.assertEqual(pt.value, Decimal('158.900000'))
        self.assertEqual(pt.published_at, datetime(2026, 4, 2, 23, 59, 59, tzinfo=timezone.utc))

    def test_defillama_and_fng_ingestion(self):
        # 2026-04-01 00:00:00 UTC = 1775001600, 2026-04-02 00:00:00 UTC = 1775088000
        defillama_payload = [
            {'date': '1775001600', 'totalCirculatingUSD': {'peggedUSD': 205123456789.12}},
            {'date': '1775088000', 'totalCirculatingUSD': {'peggedUSD': 206500000000.5}},
        ]
        fng_payload = {
            'name': 'Fear and Greed Index',
            'data': [
                {'value': '74', 'value_classification': 'Greed', 'timestamp': '1775088000'},
                {'value': '68', 'value_classification': 'Greed', 'timestamp': '1775001600'},
            ],
        }

        def fake_get(url, *args, **kwargs):
            if 'stablecoins.llama.fi' in url:
                return _mock_response(json_data=defillama_payload)
            if 'api.alternative.me/fng' in url:
                return _mock_response(json_data=fng_payload)
            raise AssertionError(f"Unexpected URL: {url}")

        with patch('apps.market_data.fundamentals_ingestion.requests.get', side_effect=fake_get):
            res_dl = FundamentalIngestionService.sync_defillama_stablecoins(backfill_days=3650)
            res_fng = FundamentalIngestionService.sync_fear_and_greed(backfill_days=3650)

        self.assertEqual(res_dl['count'], 2)
        self.assertEqual(res_fng['count'], 2)

        dl_pt = MacroSeriesPoint.objects.get(
            series_code='STABLECOIN_MCAP_USD',
            observation_date=date(2026, 4, 2),
        )
        self.assertEqual(dl_pt.source, 'defillama')
        self.assertEqual(dl_pt.value, Decimal('206500000000.500000'))

        fng_pt = MacroSeriesPoint.objects.get(
            series_code='CRYPTO_FNG',
            observation_date=date(2026, 4, 2),
        )
        self.assertEqual(fng_pt.source, 'alternative_me')
        self.assertEqual(fng_pt.value, Decimal('74.000000'))

    def test_gdelt_ingestion_deduplicates_and_assigns_topic_severity(self):
        oil_articles = {
            'articles': [
                {
                    'url': 'https://news.example/strait-hormuz-oil',
                    'title': 'Oil tanker blockade fears spike in Strait of Hormuz after missile attack',
                    'seendate': '20260402T103000Z',
                    'domain': 'news.example',
                    'sourcecountry': 'Iran',
                    'tone': -7.4,
                },
                # Duplicate URL across same or second call
                {
                    'url': 'https://news.example/strait-hormuz-oil',
                    'title': 'Oil tanker blockade fears spike in Strait of Hormuz after missile attack',
                    'seendate': '20260402T103000Z',
                    'domain': 'news.example',
                    'sourcecountry': 'Iran',
                    'tone': -7.4,
                },
            ],
        }
        conflict_articles = {
            'articles': [
                {
                    'url': 'https://news.example/ukraine-energy-strike',
                    'title': 'Airstrike targets Ukraine power grid overnight',
                    'seendate': '20260402T120000Z',
                    'domain': 'news.example',
                    'sourcecountry': 'Ukraine',
                    'tone': -6.0,
                },
            ],
        }
        sanctions_articles = {
            'articles': [
                {
                    'url': 'https://news.example/tariff-sanctions',
                    'title': 'US announces new trade sanctions and tariff embargo on energy exports',
                    'seendate': '20260402T140000Z',
                    'domain': 'news.example',
                    'sourcecountry': 'United States',
                    'tone': -3.5,
                },
            ],
        }

        def fake_get(url, params=None, *args, **kwargs):
            query = (params or {}).get('query', '').lower()
            if 'oil' in query or 'opec' in query or 'hormuz' in query:
                return _mock_response(json_data=oil_articles)
            if 'sanction' in query or 'tariff' in query:
                return _mock_response(json_data=sanctions_articles)
            return _mock_response(json_data=conflict_articles)

        with patch('apps.market_data.fundamentals_ingestion.time.sleep'), \
             patch('apps.market_data.fundamentals_ingestion.requests.get', side_effect=fake_get):
            res1 = FundamentalIngestionService.sync_gdelt_events(timespan='72h')
            res2 = FundamentalIngestionService.sync_gdelt_events(timespan='72h')

        self.assertEqual(GeopoliticalEvent.objects.filter(source='gdelt').count(), 3)
        self.assertEqual(res1['count'], 3)
        self.assertEqual(res2['count'], 3)

        hormuz = GeopoliticalEvent.objects.get(url='https://news.example/strait-hormuz-oil')
        self.assertEqual(hormuz.topic, 'oil_energy')
        self.assertEqual(hormuz.region, 'middle_east')
        self.assertGreaterEqual(hormuz.severity, 3)
        self.assertLessEqual(hormuz.severity, 5)
        self.assertEqual(len(hormuz.external_id), 40)

        ukr = GeopoliticalEvent.objects.get(url='https://news.example/ukraine-energy-strike')
        self.assertEqual(ukr.topic, 'armed_conflict')
        self.assertEqual(ukr.region, 'eastern_europe')

        sanc = GeopoliticalEvent.objects.get(url='https://news.example/tariff-sanctions')
        self.assertEqual(sanc.topic, 'sanctions_trade')

    def test_acled_skips_gracefully_without_credentials(self):
        with patch.dict('os.environ', {'ACLED_API_KEY': '', 'ACLED_EMAIL': ''}, clear=False):
            with patch('apps.market_data.fundamentals_ingestion.requests.get') as mock_get:
                res = FundamentalIngestionService.sync_acled_events(days=30)

        self.assertEqual(res, {'skipped': True, 'count': 0})
        mock_get.assert_not_called()

    @tag('network')
    def test_network_error_isolated_per_connector(self):
        fng_payload = {
            'data': [
                {'value': '55', 'value_classification': 'Neutral', 'timestamp': '1775088000'},
            ],
        }

        def fake_get(url, *args, **kwargs):
            if 'fred.stlouisfed.org' in url:
                raise requests.ConnectionError('FRED unreachable')
            if 'api.alternative.me/fng' in url:
                return _mock_response(json_data=fng_payload)
            raise requests.Timeout('Unexpected source timeout')

        with patch.dict('os.environ', {'FRED_API_KEY': '', 'ACLED_API_KEY': '', 'ACLED_EMAIL': ''}, clear=False):
            with patch('apps.market_data.fundamentals_ingestion.requests.get', side_effect=fake_get):
                summary = FundamentalIngestionService.sync_all(
                    backfill_days=3650,
                    only=['fred', 'fng', 'acled'],
                )

        self.assertIn('fred', summary['errors'])
        self.assertNotIn('fng', summary['errors'])
        self.assertNotIn('acled', summary['errors'])
        self.assertEqual(summary['results']['fng']['count'], 1)
        self.assertTrue(summary['results']['acled']['skipped'])
        self.assertEqual(MacroSeriesPoint.objects.filter(series_code='CRYPTO_FNG').count(), 1)

    def test_default_sources_include_macro_energy_rss_and_command_runs(self):
        ids = {s['id'] for s in DEFAULT_SOURCES}
        self.assertIn('rss_eia_energy', ids)
        self.assertIn('rss_oilprice', ids)
        self.assertEqual(
            FRED_SERIES,
            ('DCOILWTICO', 'DCOILBRENTEU', 'DTWEXBGS', 'DGS10', 'FEDFUNDS', 'VIXCLS', 'CPIAUCSL'),
        )

        out = StringIO()
        with patch.object(
            FundamentalIngestionService,
            'sync_all',
            return_value={'results': {'acled': {'skipped': True, 'count': 0}}, 'errors': {}, 'total_count': 0},
        ) as mock_sync:
            with patch('apps.decision.vector_store.index_rag_documents', return_value={'indexed': 0}) as mock_reindex:
                call_command('sync_fundamentals', '--backfill-days', '30', '--only', 'acled', '--reindex-rag', stdout=out)

        mock_sync.assert_called_once_with(backfill_days=30, only=['acled'])
        mock_reindex.assert_called_once_with()
        self.assertIn('acled', out.getvalue())

    @tag('network')
    def test_http_error_sanitizes_fred_and_acled_secrets_from_errors_and_logs(self):
        def fake_fred_get(url, *args, **kwargs):
            raise requests.HTTPError(
                "400 Client Error: Bad Request for url: "
                "https://api.stlouisfed.org/fred/series/observations?series_id=DCOILWTICO&api_key=SECRET_FRED_123&file_type=json"
            )

        with patch.dict('os.environ', {'FRED_API_KEY': 'SECRET_FRED_123'}, clear=False):
            with patch('apps.market_data.fundamentals_ingestion.requests.get', side_effect=fake_fred_get):
                with self.assertLogs('apps.market_data.fundamentals_ingestion', level='WARNING') as fred_logs:
                    summary = FundamentalIngestionService.sync_all(only=['fred'])
                with self.assertRaises(RuntimeError) as fred_exc:
                    FundamentalIngestionService.sync_fred(series=('DCOILWTICO',))

        self.assertIn('fred', summary['errors'])
        self.assertNotIn('SECRET_FRED_123', summary['errors']['fred'])
        self.assertIn('api_key=***', summary['errors']['fred'])
        self.assertNotIn('SECRET_FRED_123', str(fred_exc.exception))
        self.assertNotIn('SECRET_FRED_123', '\n'.join(fred_logs.output))

        def fake_acled_get(url, *args, **kwargs):
            raise requests.HTTPError(
                "403 Client Error: Forbidden for url: "
                "https://api.acleddata.com/acled/read?key=SECRET_ACLED_999&email=a%40b.com&limit=500"
            )

        with patch.dict(
            'os.environ',
            {'ACLED_API_KEY': 'SECRET_ACLED_999', 'ACLED_EMAIL': 'a@b.com'},
            clear=False,
        ):
            with patch('apps.market_data.fundamentals_ingestion.requests.get', side_effect=fake_acled_get):
                with self.assertLogs('apps.market_data.fundamentals_ingestion', level='WARNING') as acled_logs:
                    acled_summary = FundamentalIngestionService.sync_all(only=['acled'])
                with self.assertRaises(requests.HTTPError) as acled_exc:
                    FundamentalIngestionService.sync_acled_events()

        for text in (
            acled_summary['errors']['acled'],
            str(acled_exc.exception),
            '\n'.join(acled_logs.output),
        ):
            self.assertNotIn('SECRET_ACLED_999', text)
            self.assertNotIn('a@b.com', text)
            self.assertNotIn('a%40b.com', text)
            self.assertIn('key=***', text)
            self.assertIn('email=***', text)

    def test_gdelt_region_classification_uses_word_boundaries(self):
        self.assertEqual(_classify_region("Focus on global markets and menu choices"), 'global')
        self.assertEqual(_classify_region("US tariff policy update"), 'north_america')
        self.assertEqual(_classify_region("U.S. energy exports"), 'north_america')
        self.assertEqual(_classify_region("EU energy summit"), 'europe')
        self.assertEqual(_classify_region("UK inflation report"), 'europe')

    def test_gpr_index_strips_utf8_bom(self):
        bom_csv = b'\xef\xbb\xbfDAY,GPRD\n20260401,142.35\n'
        resp = MagicMock()
        resp.status_code = 200
        resp.content = bom_csv
        resp.text = bom_csv.decode('latin-1')
        resp.raise_for_status = MagicMock()

        with patch('apps.market_data.fundamentals_ingestion.requests.get', return_value=resp):
            res = FundamentalIngestionService.sync_gpr_index(backfill_days=3650)

        self.assertEqual(res['count'], 1)
        pt = MacroSeriesPoint.objects.get(series_code='GPR_INDEX', observation_date=date(2026, 4, 1))
        self.assertEqual(pt.value, Decimal('142.350000'))

    def test_gpr_index_parses_stata_118_dta(self):
        import struct

        # Minimal Stata 118 .dta with DAY (str8) and GPRD (float32), including a Stata missing sentinel row
        vnames = b'DAY'.ljust(129, b'\x00') + b'GPRD'.ljust(129, b'\x00')
        row1 = struct.pack('<8sf', b'20260401', 148.25)
        row2 = struct.pack('<8sf', b'20260402', 1.8e38)  # Stata missing float
        row3 = struct.pack('<8sf', b'20260403', 162.5)
        dta_bytes = (
            b'<stata_dta><header><release>118</release><byteorder>LSF</byteorder>'
            + b'<K>' + struct.pack('<H', 2) + b'</K>'
            + b'<N>' + struct.pack('<Q', 3) + b'</N>'
            + b'</header>'
            + b'<variable_types>' + struct.pack('<2H', 8, 65527) + b'</variable_types>'
            + b'<varnames>' + vnames + b'</varnames>'
            + b'<data>' + row1 + row2 + row3 + b'</data></stata_dta>'
        )
        resp = MagicMock()
        resp.status_code = 200
        resp.content = dta_bytes
        resp.raise_for_status = MagicMock()

        with patch('apps.market_data.fundamentals_ingestion.requests.get', return_value=resp):
            res = FundamentalIngestionService.sync_gpr_index(backfill_days=3650)

        self.assertEqual(res['count'], 2)
        self.assertEqual(
            MacroSeriesPoint.objects.get(series_code='GPR_INDEX', observation_date=date(2026, 4, 1)).value,
            Decimal('148.250000'),
        )
        self.assertEqual(
            MacroSeriesPoint.objects.get(series_code='GPR_INDEX', observation_date=date(2026, 4, 3)).value,
            Decimal('162.500000'),
        )

    @tag('network')
    def test_gdelt_retries_on_429_and_paces_topic_requests(self):
        resp_429 = MagicMock()
        resp_429.status_code = 429
        resp_429.headers = {'Retry-After': '5'}

        ok_payload = {
            'articles': [
                {
                    'url': 'https://news.example/retry-ok',
                    'title': 'OPEC crude supply disruption warning',
                    'seendate': '20260402T103000Z',
                    'domain': 'news.example',
                    'sourcecountry': 'Qatar',
                    'tone': -4.0,
                },
            ],
        }
        calls = {'n': 0}

        def fake_get(*args, **kwargs):
            calls['n'] += 1
            if calls['n'] == 1:
                return resp_429
            return _mock_response(json_data=ok_payload)

        with patch('apps.market_data.fundamentals_ingestion.time.sleep') as mock_sleep, \
             patch('apps.market_data.fundamentals_ingestion.requests.get', side_effect=fake_get):
            res = FundamentalIngestionService.sync_gdelt_events(timespan='72h')

        self.assertEqual(res['count'], 1)
        # 1 неудачный 429 + по одному успешному вызову на каждую тему (англ. и рус.).
        self.assertEqual(calls['n'], 7)
        self.assertGreaterEqual(mock_sleep.call_count, 3)

    def test_gdelt_has_russian_topic_variants(self):
        """Новости для пользователя должны приходить и на русском."""
        from apps.market_data.fundamentals_ingestion import GDELT_TOPIC_QUERIES

        russian = [(topic, query) for topic, query in GDELT_TOPIC_QUERIES if 'sourcelang:russian' in query]
        self.assertEqual(
            {topic for topic, _ in russian},
            {'oil_energy', 'armed_conflict', 'sanctions_trade'},
        )
        for _, query in russian:
            self.assertTrue(
                any('а' <= ch.lower() <= 'я' for ch in query),
                f'русский запрос без кириллицы: {query}',
            )

    @tag('network')
    def test_gdelt_skips_failing_topic_without_losing_others(self):
        """Одна недоступная тема не должна обнулять уже собранные новости."""
        ok_payload = {
            'articles': [
                {
                    'url': 'https://news.example/ru-ok',
                    'title': 'Санкции ударили по поставкам нефти',
                    'seendate': '20260402T103000Z',
                    'domain': 'news.example',
                    'sourcecountry': 'Russia',
                    'tone': -5.0,
                },
            ],
        }

        def fake_get(*args, **kwargs):
            params = kwargs.get('params') or {}
            if 'sourcelang:russian' in str(params.get('query') or ''):
                return _mock_response(status_code=429)
            return _mock_response(json_data=ok_payload)

        with patch('apps.market_data.fundamentals_ingestion.time.sleep'), \
             patch('apps.market_data.fundamentals_ingestion.requests.get', side_effect=fake_get):
            res = FundamentalIngestionService.sync_gdelt_events(timespan='72h')

        self.assertEqual(res['count'], 1)
        self.assertEqual(GeopoliticalEvent.objects.filter(source='gdelt').count(), 1)
        self.assertEqual(res['topics']['oil_energy'], 1)

    @tag('network')
    def test_gdelt_network_error_does_not_abort_sync(self):
        ok_payload = {'articles': [{
            'url': 'https://news.example/net-ok',
            'title': 'Pipeline disruption in the Gulf',
            'seendate': '20260402T103000Z',
            'domain': 'news.example',
            'sourcecountry': 'Qatar',
            'tone': -4.0,
        }]}

        def fake_get(*args, **kwargs):
            params = kwargs.get('params') or {}
            if 'нефть' in str(params.get('query') or ''):
                raise requests.ConnectionError('network down')
            return _mock_response(json_data=ok_payload)

        with patch('apps.market_data.fundamentals_ingestion.time.sleep'), \
             patch('apps.market_data.fundamentals_ingestion.requests.get', side_effect=fake_get):
            res = FundamentalIngestionService.sync_gdelt_events(timespan='72h')

        self.assertEqual(res['count'], 1)
        self.assertEqual(res['topics']['oil_energy'], 1)

    def test_russian_headlines_get_region_and_severity(self):
        from apps.market_data.fundamentals_ingestion import _estimate_severity

        self.assertEqual(_classify_region('Ракетный удар по энергетике Украины'), 'eastern_europe')
        self.assertEqual(_classify_region('Санкции против Ирана усиливаются'), 'middle_east')
        self.assertEqual(_classify_region('Танкеры не могут пройти Ормузский пролив'), 'middle_east')
        self.assertGreaterEqual(_estimate_severity('Ракетный удар по Киеву', 'armed_conflict'), 4)
        self.assertGreaterEqual(_estimate_severity('Новые санкции против экспорта', 'sanctions_trade'), 2)

    def test_looks_russian_title_rejects_other_cyrillic_languages(self):
        from apps.market_data.fundamentals_ingestion import _looks_russian_title

        self.assertTrue(_looks_russian_title('В Ормузском проливе горят два нефтяных танкера'))
        self.assertTrue(_looks_russian_title('Объект в Подмосковье объявил о съезде'))
        self.assertFalse(_looks_russian_title('Зеленський дав військовим сигнал щодо долі мосту'))
        self.assertFalse(_looks_russian_title('От Черно до Средиземно море: новият обхват'))
        self.assertFalse(_looks_russian_title('Влада Србије саопштила о одлуци'))
        # Латиница не считается «нерусской кириллицей» — её отсекает сам GDELT-запрос.
        self.assertTrue(_looks_russian_title('OPEC oil supply'))

    def test_gdelt_russian_query_drops_non_russian_cyrillic(self):
        """По sourcelang:russian GDELT подмешивает украинские заголовки."""
        ru_payload = {
            'articles': [
                {
                    'url': 'https://news.example/ua',
                    'title': 'Українські військові повідомили про обстріл',
                    'seendate': '20260402T103000Z',
                    'domain': 'news.example',
                    'sourcecountry': 'Ukraine',
                    'tone': -5.0,
                },
                {
                    'url': 'https://news.example/ru',
                    'title': 'Минобороны сообщило об ударе по складам',
                    'seendate': '20260402T103000Z',
                    'domain': 'news.example',
                    'sourcecountry': 'Russia',
                    'tone': -5.0,
                },
            ],
        }

        def fake_get(*args, **kwargs):
            params = kwargs.get('params') or {}
            if 'sourcelang:russian' in str(params.get('query') or ''):
                return _mock_response(json_data=ru_payload)
            return _mock_response(json_data={'articles': []})

        with patch('apps.market_data.fundamentals_ingestion.time.sleep'), \
             patch('apps.market_data.fundamentals_ingestion.requests.get', side_effect=fake_get):
            FundamentalIngestionService.sync_gdelt_events(timespan='72h')

        titles = list(
            GeopoliticalEvent.objects.filter(source='gdelt').values_list('title', flat=True)
        )
        self.assertTrue(titles)
        self.assertFalse(any('Українські' in t for t in titles))
        self.assertTrue(any('Минобороны' in t for t in titles))
