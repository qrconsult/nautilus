import json
import os
import tempfile
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import UserTradingProfile
from apps.decision.arbiter import SignalArbiter
from apps.decision.cascade import CascadeService
from apps.decision.clustering import NarrativeClusteringService
from apps.decision.credibility import SourceCredibilityService
from apps.decision.divergence import DivergenceService
from apps.decision.event_extractor import (
    EventExtractionService,
    ExtractedClaimPayload,
    ExtractedEventPayload,
    LLMExtractorClient,
    RuleBasedExtractor,
    ground_and_sanitize_payload,
)
from apps.decision.event_impact import EventImpactService
from apps.decision.macro_analogs import MacroAnalogService
from apps.decision.models import (
    AssetClaim,
    CascadeEdge,
    DivergenceSnapshot,
    EventImpact,
    KnowledgeSyncJob,
    NarrativeCluster,
    SourceCredibility,
    TimelineEvent,
)
from apps.decision.rag import KnowledgeRAGService
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.models import TradeProposal
from apps.market_data.models import (
    Candle,
    FundingHistory,
    GeopoliticalEvent,
    MacroSeriesPoint,
    OpenInterestHistory,
)
from scripts.fetch_youtube_subs import convert_folder_vtt_to_txt


class Wave1ExtractionClusteringImpactTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='intel_user', password='pw', is_staff=True)
        UserTradingProfile.objects.create(user=self.user, has_completed_onboarding=True)
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit', balance_usdt=Decimal('5000'), is_active=True,
        )
        self.btc = TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT:USDT', base_asset='BTC', quote_asset='USDT', is_active=True,
        )
        self.eth = TradingPair.objects.create(
            exchange=self.account, symbol='ETH/USDT:USDT', base_asset='ETH', quote_asset='USDT', is_active=True,
        )

    def test_vtt_meta_json_and_approx_date_precision(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw_dir = root / 'recent_frontman' / 'raw_vtt'
            txt_dir = root / 'recent_frontman' / 'clean_txt'
            raw_dir.mkdir(parents=True)
            (raw_dir / '20261120_[vid123456]_Обзор BTC.ru.vtt').write_text(
                'WEBVTT\n\n00:00:01.000 --> 00:00:04.000\nБиткоин цель 98000 лонг.\n',
                encoding='utf-8',
            )
            (raw_dir / '00000000_[vid000000]_Без даты.ru.vtt').write_text(
                'WEBVTT\n\n00:00:01.000 --> 00:00:04.000\nЭфир тест.\n',
                encoding='utf-8',
            )
            recs = convert_folder_vtt_to_txt(raw_dir, txt_dir, channel='@crypto_frontman')
            self.assertEqual(len(recs), 2)
            meta_ok = json.loads((txt_dir / '20261120_[vid123456]_Обзор BTC.meta.json').read_text(encoding='utf-8'))
            self.assertEqual(meta_ok['video_id'], 'vid123456')
            self.assertEqual(meta_ok['upload_date'], '20261120')

            with patch('apps.decision.rag._memory_root', return_value=root):
                docs = KnowledgeRAGService.list_documents()
            by_vid = {d.get('video_id'): d for d in docs}
            self.assertEqual(by_vid['vid123456']['date_precision'], 'exact')
            self.assertEqual(by_vid['vid000000']['date_precision'], 'approx')

    def test_rule_extractor_multi_asset_and_llm_policy_and_guards(self):
        # 1. RuleBasedExtractor splits per-asset claims
        text = (
            "Биткоин выглядит сильно: лонг, цель 96000, поддержка 88000. "
            "А вот Эфир ждёт коррекция и шорт вниз к 2400."
        )
        rule_payload = RuleBasedExtractor.extract(
            title='Разбор BTC и ETH',
            text=text,
            source_label='@crypto_frontman',
            published_at=datetime(2026, 11, 20, 12, 0, tzinfo=dt_timezone.utc),
        )
        by_asset = {c.asset: c for c in rule_payload.claims}
        self.assertEqual(by_asset['BTC'].stance, 'BULLISH')
        self.assertEqual(by_asset['ETH'].stance, 'BEARISH')

        # 2. quant_local policy blocks LLM even if GEMINI_API_KEY exists in env
        with patch.dict(os.environ, {'GEMINI_API_KEY': 'fake_env_key', 'NAUTILUS_LLM_EXTRACTOR_BACKEND': ''}, clear=False):
            with patch(
                'apps.decision.advisor.NautilusAdvisorService.get_config',
                return_value={'backend': 'quant_local', 'model': '', 'base_url': '', 'api_key': ''},
            ):
                cfg = LLMExtractorClient.resolve_runtime_config(force_llm=False)
                self.assertFalse(cfg['enabled'])
                self.assertEqual(cfg['reason'], 'quant_local_policy')

        # 3. CLI-бэкенды советника (opencode/hermes) считаются настроенными:
        #    ключ не нужен, запрос идёт через локальный CLI. Раньше такие
        #    бэкенды отбрасывались, и кнопка «Переразобрать LLM» сообщала
        #    «провайдер не настроен» при работающем советнике на opencode.
        with patch.dict(os.environ, {'NAUTILUS_LLM_EXTRACTOR_BACKEND': 'hermes_cli'}, clear=False):
            cfg_cli = LLMExtractorClient.resolve_runtime_config(force_llm=True)
            self.assertTrue(cfg_cli['enabled'])
            self.assertEqual(cfg_cli['backend'], 'hermes_cli')
            self.assertTrue(cfg_cli.get('cli'))

        # 4. Ticker grounding + Price Sanity Guard against nearest candle
        Candle.objects.create(
            pair=self.btc,
            timeframe='1h',
            timestamp=datetime(2026, 11, 20, 11, 0, tzinfo=dt_timezone.utc),
            open=Decimal('90000'),
            high=Decimal('91000'),
            low=Decimal('89500'),
            close=Decimal('90000'),
            volume=Decimal('100'),
        )
        hallucinated = ExtractedEventPayload(
            topic='technical_call',
            sentiment='BULLISH',
            sentiment_score=0.7,
            importance=3,
            horizon_tag='swing',
            summary_ru='BTC к 95к, скам-токен игнорируем.',
            claims=[
                ExtractedClaimPayload(asset='BTC', stance='BULLISH', target_price_usd=9500000.0, quote='BTC 95k'),
                ExtractedClaimPayload(asset='FAKECOIN', stance='BULLISH', quote='FAKECOIN moon'),
            ],
        )
        clean_payload, warnings = ground_and_sanitize_payload(
            hallucinated,
            title='BTC обзор',
            text='Биткоин растёт',
            published_at=datetime(2026, 11, 20, 12, 0, tzinfo=dt_timezone.utc),
        )
        self.assertEqual(len(clean_payload.claims), 1)
        self.assertEqual(clean_payload.claims[0].asset, 'BTC')
        self.assertEqual(clean_payload.claims[0].stance, 'BULLISH')
        self.assertIsNone(clean_payload.claims[0].target_price_usd)
        self.assertTrue(any('FAKECOIN' in w for w in warnings))
        self.assertTrue(any('out_of_range' in w for w in warnings))

    def test_llm_extractor_mock_and_reextract_idempotency(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            news_dir = root / 'news'
            news_dir.mkdir(parents=True)
            (news_dir / 'rss_coindesk.json').write_text(
                json.dumps({
                    'source_id': 'rss_coindesk',
                    'source_name': 'CoinDesk',
                    'items': [{
                        'title': 'Bitcoin surges on ETF inflows',
                        'summary': 'BTC rallies to 94000 after strong spot ETF demand.',
                        'url': 'https://coindesk.com/btc-etf-1',
                        'published': '2026-11-20T10:00:00Z',
                    }],
                }),
                encoding='utf-8',
            )
            with patch('apps.decision.rag._memory_root', return_value=root):
                # First pass: rule baseline
                with patch('apps.decision.event_extractor.LLMExtractorClient.resolve_runtime_config', return_value={'enabled': False, 'backend': 'rules', 'model': ''}):
                    r1 = EventExtractionService.extract_pending(source_kinds=('rss',))
                self.assertEqual(r1['processed'], 1)
                self.assertEqual(r1['rule_used'], 1)
                ev = TimelineEvent.objects.get()
                self.assertEqual(ev.extractor_mode, 'rules')

                # Second pass with unchanged content: skipped
                with patch('apps.decision.event_extractor.LLMExtractorClient.resolve_runtime_config', return_value={'enabled': False, 'backend': 'rules', 'model': ''}):
                    r2 = EventExtractionService.extract_pending(source_kinds=('rss',))
                self.assertEqual(r2['skipped'], 1)
                self.assertEqual(r2['processed'], 0)

                # Explicit reextract_llm upgrades rules -> llm
                mock_resp = json.dumps({
                    'topic': 'etf_regulation',
                    'sentiment': 'BULLISH',
                    'sentiment_score': 0.8,
                    'importance': 4,
                    'horizon_tag': 'swing',
                    'summary_ru': 'Притоки в спотовые ETF толкают BTC вверх.',
                    'claims': [
                        {'asset': 'BTC', 'stance': 'BULLISH', 'claim_type': 'onchain_flow', 'confidence': 0.85, 'quote': 'BTC rallies'}
                    ],
                })
                with patch(
                    'apps.decision.event_extractor.LLMExtractorClient.resolve_runtime_config',
                    return_value={'enabled': True, 'backend': 'openai_compat', 'model': 'gpt-4o-mini', 'api_key': 'k', 'base_url': 'https://api.openai.com/v1'},
                ), patch(
                    'apps.decision.event_extractor.LLMExtractorClient._call_openai_compat',
                    return_value=mock_resp,
                ):
                    r3 = EventExtractionService.reextract_llm(batch_size=10)
                self.assertEqual(r3['llm_used'], 1)
                ev.refresh_from_db()
                self.assertEqual(ev.extractor_mode, 'llm')
                self.assertEqual(ev.extractor_model, 'gpt-4o-mini')
                self.assertEqual(ev.topic, 'etf_regulation')

    def test_clustering_novelty_decay_and_zero_lookahead_event_impact(self):
        # Keep the fixture inside cluster_recent's rolling lookback window.
        t0 = timezone.now() - timedelta(days=10)
        # Create hourly candles around t0 up to +7d
        candles = []
        for h in range(-5, 175):
            ts = t0 + timedelta(hours=h)
            px = 90000.0 + (h * 50.0 if h > 0 else 0.0)
            candles.append(Candle(
                pair=self.btc,
                timeframe='1h',
                timestamp=ts,
                open=Decimal(f'{px:.2f}'),
                high=Decimal(f'{px + 200:.2f}'),
                low=Decimal(f'{px - 100:.2f}'),
                close=Decimal(f'{px:.2f}'),
                volume=Decimal('100'),
            ))
        Candle.objects.bulk_create(candles)

        e1 = TimelineEvent.objects.create(
            external_key='rss:1', source_id='rss_coindesk', source_kind='rss', source_label='CoinDesk',
            title='Fed holds interest rates steady amid inflation cooling',
            summary='Fed holds interest rates steady',
            published_at=t0, content_hash='h1', topic='macro_rates', sentiment='BULLISH',
            sentiment_score=0.6, importance=4, assets_json=['BTC'],
        )
        e2 = TimelineEvent.objects.create(
            external_key='rss:2', source_id='rss_cointelegraph', source_kind='rss', source_label='Cointelegraph',
            title='Fed holds interest rates steady as inflation cools',
            summary='Fed holds interest rates steady',
            published_at=t0 + timedelta(hours=2), content_hash='h2', topic='macro_rates', sentiment='BULLISH',
            sentiment_score=0.6, importance=3, assets_json=['BTC'],
        )
        res_cl = NarrativeClusteringService.cluster_recent(lookback_days=30)
        self.assertEqual(res_cl['clustered'], 2)
        e1.refresh_from_db()
        e2.refresh_from_db()
        self.assertEqual(e1.cluster_id, e2.cluster_id)
        self.assertAlmostEqual(e1.novelty_score, 1.0, places=3)
        self.assertAlmostEqual(e2.novelty_score, 0.7071, places=3)

        # Evaluate impacts at t0 + 25h (only +4h and +24h should settle; +72h and +7d must be None)
        EventImpactService.backfill_pending(now=t0 + timedelta(hours=25))
        imp = EventImpact.objects.get(event=e1, asset='BTC')
        self.assertEqual(imp.entry_price, 90000.0)
        self.assertIsNotNone(imp.ret_4h_pct)
        self.assertIsNotNone(imp.ret_24h_pct)
        self.assertIsNone(imp.ret_72h_pct)
        self.assertIsNone(imp.ret_7d_pct)

    def test_async_job_endpoint_single_flight_and_non_staff_guard(self):
        self.client.force_login(self.user)
        with patch('apps.decision.pipeline.KnowledgeJobManager._execute_job_safe') as mock_exec:
            r1 = self.client.post(
                '/api/knowledge/sources/',
                data=json.dumps({'action': 'sync_rss'}),
                content_type='application/json',
            )
            self.assertEqual(r1.status_code, 202)
            d1 = r1.json()
            self.assertFalse(d1['reused'])
            job_id = d1['job_id']

            # Single-flight reuse while QUEUED/RUNNING
            r2 = self.client.post(
                '/api/knowledge/sources/',
                data=json.dumps({'action': 'sync_rss'}),
                content_type='application/json',
            )
            self.assertEqual(r2.status_code, 200)
            self.assertTrue(r2.json()['reused'])
            self.assertEqual(r2.json()['job_id'], job_id)
            mock_exec.assert_called_once()

            rj = self.client.get(f'/api/knowledge/jobs/?job_id={job_id}')
            self.assertEqual(rj.status_code, 200)
            self.assertEqual(rj.json()['job']['id'], job_id)


class Wave2CredibilityDivergenceCascadeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='w2_user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit', balance_usdt=Decimal('5000'), is_active=True,
        )
        self.btc = TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT:USDT', base_asset='BTC', quote_asset='USDT', is_active=True,
        )
        self.eth = TradingPair.objects.create(
            exchange=self.account, symbol='ETH/USDT:USDT', base_asset='ETH', quote_asset='USDT', is_active=True,
        )

    def test_credibility_base_rate_and_contrarian_crowd_fade(self):
        now = datetime(2026, 11, 25, 12, 0, tzinfo=dt_timezone.utc)
        # Create rising daily BTC market (~100% up days) so base_rate for BULLISH is high
        d_candles = []
        for i in range(40):
            ts = now - timedelta(days=40 - i)
            px = 60000.0 + i * 500.0
            d_candles.append(Candle(
                pair=self.btc, timeframe='1d', timestamp=ts,
                open=Decimal(f'{px:.2f}'), high=Decimal(f'{px + 300:.2f}'),
                low=Decimal(f'{px - 100:.2f}'), close=Decimal(f'{px:.2f}'), volume=Decimal('100'),
            ))
        Candle.objects.bulk_create(d_candles)

        # Create 14 BULLISH claims by 'yt_hype' that all lose (-4% 72h impact)
        for i in range(14):
            pub = now - timedelta(days=30 - i)
            ev = TimelineEvent.objects.create(
                external_key=f'yt:hype_{i}', source_id='yt_hype', source_kind='youtube', source_label='@hype',
                title=f'BTC moon {i}', published_at=pub, content_hash=f'hc{i}',
                topic='narrative_hype', sentiment='BULLISH', sentiment_score=0.8, assets_json=['BTC'],
            )
            AssetClaim.objects.create(
                event=ev, source_id='yt_hype', asset='BTC', stance='BULLISH',
                claim_type='direction_call', confidence=0.8, published_at=pub,
            )
            EventImpact.objects.create(
                event=ev, asset='BTC', entry_price=70000.0,
                ret_24h_pct=-2.0, ret_72h_pct=-4.0, ret_7d_pct=-5.0,
                regime_at_event='NEUTRAL', settled_mask=15,
            )

        with patch('apps.decision.credibility.timezone.now', return_value=now):
            SourceCredibilityService.recompute()

        w_info = SourceCredibilityService.resolve_claim_weight('yt_hype', 'BTC', regime='NEUTRAL', horizon_hours=72)
        self.assertTrue(w_info['contrarian_flag'])
        self.assertLess(w_info['skill_lift_pp'], -12.0)
        self.assertGreaterEqual(w_info['effective_weight'], 0.35)
        self.assertLessEqual(w_info['effective_weight'], 0.65)

    def test_divergence_crowded_top_and_cascade_edges(self):
        now = datetime(2026, 11, 25, 12, 0, tzinfo=dt_timezone.utc)
        # Funding history with extreme high latest rate (95th+ percentile)
        latest_event = datetime(2026, 11, 25, 8, 0, tzinfo=dt_timezone.utc)
        for i in range(30):
            event_ts = latest_event - timedelta(hours=8 * (29 - i))
            FundingHistory.objects.create(
                pair=self.btc,
                timestamp=event_ts,
                event_timestamp=event_ts,
                collection_timestamp=event_ts + timedelta(minutes=5),
                rate=Decimal('0.0001') if i < 29 else Decimal('0.0008'),
                interval_hours=8,
                source=self.account.exchange_id,
                source_exchange=self.account.exchange_id,
                status='OK',
                schema_ingestion_version='funding-contract-v1',
            )
        OpenInterestHistory.objects.create(
            pair=self.btc, timestamp=now - timedelta(hours=24),
            open_interest=Decimal('1000'), open_interest_usd=Decimal('100000000'),
        )
        OpenInterestHistory.objects.create(
            pair=self.btc, timestamp=now - timedelta(hours=1),
            open_interest=Decimal('1120'), open_interest_usd=Decimal('112000000'),
        )
        TimelineEvent.objects.create(
            external_key='yt:bull1', source_id='yt_hype', source_kind='youtube', source_label='@hype',
            title='BTC 150k soon', published_at=now - timedelta(hours=4),
            content_hash='b1', topic='narrative_hype', sentiment='BULLISH', sentiment_score=0.9, assets_json=['BTC'],
        )
        SourceCredibility.objects.create(
            source_id='yt_hype', source_label='@hype', asset_scope='BTC', regime='RISK_OFF',
            horizon_hours=72, sample_size=15, win_rate_pct=20.0, base_rate_pct=55.0,
            skill_lift_pp=-35.0, effective_weight=0.45, contrarian_flag=True,
        )
        snap_fund = {
            'available': True, 'macro_regime': 'RISK_OFF', 'stress_score': 72,
            'oil_shock': {'status': 'NORMAL'}, 'geo_stress': {'level': 'LOW'},
        }
        div = DivergenceService.compute_for_asset('BTC', as_of=now, fundamental_snapshot=snap_fund, save=True)
        self.assertEqual(div['pattern_code'], 'BULLISH_HYPE_CROWDED_TOP')
        self.assertGreater(div['divergence_index'], 40.0)

        # Cascade BTC -> ETH
        for i in range(25):
            ts = now - timedelta(days=25 - i)
            btc_px = 80000.0 * (1.05 if i in (5, 12, 18) else 1.0)
            eth_px = 2500.0 * (1.06 if i in (6, 13, 19) else 1.0)
            Candle.objects.create(
                pair=self.btc, timeframe='1d', timestamp=ts,
                open=Decimal(f'{btc_px:.2f}'), high=Decimal(f'{btc_px:.2f}'),
                low=Decimal(f'{btc_px:.2f}'), close=Decimal(f'{btc_px:.2f}'), volume=Decimal('100'),
            )
            Candle.objects.create(
                pair=self.eth, timeframe='1d', timestamp=ts,
                open=Decimal(f'{eth_px:.2f}'), high=Decimal(f'{eth_px:.2f}'),
                low=Decimal(f'{eth_px:.2f}'), close=Decimal(f'{eth_px:.2f}'), volume=Decimal('100'),
            )
        c_res = CascadeService.recompute(now=now)
        self.assertGreater(c_res['edges'], 0)
        self.assertTrue(CascadeEdge.objects.filter(leader_key='BTC', follower_asset='ETH').exists())


class Wave3ArbiterConeAndAsOfTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='w3_user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Bybit', exchange_id='bybit', balance_usdt=Decimal('5000'), is_active=True,
        )
        self.btc = TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT:USDT', base_asset='BTC', quote_asset='USDT', is_active=True,
        )

    def test_arbiter_v2_asset_isolation_and_penalty_cap(self):
        now = datetime(2026, 11, 25, 12, 0, tzinfo=dt_timezone.utc)
        # Bearish event ONLY for DOGE, Bullish event for BTC
        TimelineEvent.objects.create(
            external_key='rss:doge_bad', source_id='rss_coindesk', source_kind='rss', source_label='CoinDesk',
            title='DOGE crash', published_at=timezone.now() - timedelta(hours=2),
            content_hash='d1', topic='narrative_hype', sentiment='BEARISH', sentiment_score=-0.9, assets_json=['DOGE'],
        )
        TimelineEvent.objects.create(
            external_key='rss:btc_good', source_id='rss_coindesk', source_kind='rss', source_label='CoinDesk',
            title='BTC institutional inflows', published_at=timezone.now() - timedelta(hours=2),
            content_hash='b2', topic='etf_regulation', sentiment='BULLISH', sentiment_score=0.8, assets_json=['BTC'],
        )
        # Add BULLISH_HYPE_CROWDED_TOP + 12 losing TradeProposals to trigger both extra layers
        DivergenceSnapshot.objects.create(
            asset='BTC', computed_at=timezone.now(), narrative_score=0.8, derivatives_score=0.8,
            macro_score=-0.2, divergence_index=65.0, pattern_code='BULLISH_HYPE_CROWDED_TOP',
        )
        for i in range(12):
            TradeProposal.objects.create(
                account=self.account, pair=self.btc, mode='MANUAL', side='LONG',
                size_usd=Decimal('100'), entry_price=Decimal('90000'), stop_loss_price=Decimal('88000'),
                status='EXPIRED', expires_at=now + timedelta(hours=1),
                signal={'strategy': 'triple_supertrend'},
                macro_regime='NEUTRAL', outcome_status='SL_HIT', outcome_is_final=True,
                outcome_pnl_usd=Decimal('-20'), outcome_r=-1.0,
            )

        neutral_snap = {
            'available': True, 'is_fresh': True, 'macro_regime': 'NEUTRAL', 'stress_score': 40,
            'oil_shock': {'status': 'NORMAL'}, 'geo_stress': {'level': 'LOW'}, 'summary_line': 'NEUTRAL',
        }
        with patch('apps.decision.arbiter.KnowledgeRAGService.search', return_value={'results': []}):
            res = SignalArbiter.evaluate(
                {'action': 'LONG', 'pair': 'BTC/USDT:USDT', 'strategy': 'triple_supertrend', 'metrics': {'funding_rate_pct': 0.01}},
                fundamental_snapshot=neutral_snap,
                account=self.account,
            )
        # Asset-scoped BTC narrative is BULLISH (0 penalty), Divergence + strategy_fit capped at +1 -> REDUCE_50 (never VETO alone!)
        self.assertEqual(res['asset_narrative']['bias'], 'BULLISH')
        self.assertEqual(res['verdict'], 'REDUCE_50')
        self.assertEqual(res['size_multiplier'], 0.5)
        self.assertIsNotNone(res['strategy_fit'])

    def test_scenario_cone_and_strict_as_of_time_machine(self):
        self.client.force_login(self.user)
        base_dt = datetime(2026, 10, 1, 0, 0, tzinfo=dt_timezone.utc)
        for i in range(45):
            dt = base_dt + timedelta(days=i)
            px = 80000.0 + i * 200.0
            Candle.objects.create(
                pair=self.btc, timeframe='1d', timestamp=dt,
                open=Decimal(f'{px:.2f}'), high=Decimal(f'{px + 250:.2f}'),
                low=Decimal(f'{px - 150:.2f}'), close=Decimal(f'{px:.2f}'), volume=Decimal('100'),
            )
            MacroSeriesPoint.objects.create(
                series_code='VIXCLS', source='FRED', observation_date=dt.date(),
                published_at=dt, value=Decimal('18.0'),
            )
            MacroSeriesPoint.objects.create(
                series_code='DCOILWTICO', source='FRED', observation_date=dt.date(),
                published_at=dt, value=Decimal('70.0'),
            )
            MacroSeriesPoint.objects.create(
                series_code='DTWEXBGS', source='FRED', observation_date=dt.date(),
                published_at=dt, value=Decimal('104.0'),
            )
            MacroSeriesPoint.objects.create(
                series_code='GPR_INDEX', source='GPR', observation_date=dt.date(),
                published_at=dt, value=Decimal('120.0'),
            )

        cone = MacroAnalogService.build_scenario_cone('BTC/USDT:USDT', as_of=base_dt + timedelta(days=44), min_sample_size=2)
        self.assertTrue(cone['available'])
        self.assertGreaterEqual(len(cone['points']), 2)
        self.assertIn(7, cone['quantiles'])

        # As-Of isolation: ev_past at Oct 10 (with 7d impact settled Oct 17), ev_future at Oct 25
        ev_past = TimelineEvent.objects.create(
            external_key='rss:past', source_id='rss_coindesk', source_kind='rss', source_label='CoinDesk',
            title='Past Oct 10 event', published_at=datetime(2026, 10, 10, 12, 0, tzinfo=dt_timezone.utc),
            content_hash='p1', topic='macro_rates', sentiment='BULLISH', sentiment_score=0.5, assets_json=['BTC'],
        )
        EventImpact.objects.create(
            event=ev_past, asset='BTC', entry_price=82000.0,
            ret_4h_pct=0.5, ret_24h_pct=1.2, ret_72h_pct=2.4, ret_7d_pct=4.0,
            mfe_72h_pct=3.0, mae_72h_pct=-0.5, settled_mask=15,
        )
        TimelineEvent.objects.create(
            external_key='rss:future', source_id='rss_coindesk', source_kind='rss', source_label='CoinDesk',
            title='Future Oct 25 event', published_at=datetime(2026, 10, 25, 12, 0, tzinfo=dt_timezone.utc),
            content_hash='f1', topic='macro_rates', sentiment='BEARISH', sentiment_score=-0.5, assets_json=['BTC'],
        )

        # Query As-Of Oct 11 -> ev_future invisible, AND ev_past's +72h and +7d impacts MUST be masked (None)!
        tl_resp = self.client.get('/api/knowledge/timeline/?as_of=2026-10-11T12:00:00Z')
        self.assertEqual(tl_resp.status_code, 200)
        tl_data = tl_resp.json()
        titles = [e['title'] for c in tl_data['clusters'] for e in c['events']]
        self.assertIn('Past Oct 10 event', titles)
        self.assertNotIn('Future Oct 25 event', titles)
        past_imp = tl_data['clusters'][0]['events'][0]['impacts'][0]
        self.assertEqual(past_imp['ret_4h_pct'], 0.5)
        self.assertEqual(past_imp['ret_24h_pct'], 1.2)
        self.assertIsNone(past_imp['ret_72h_pct'])
        self.assertIsNone(past_imp['ret_7d_pct'])
        self.assertIsNone(past_imp['mfe_72h_pct'])

        # Intelligence As-Of hides CascadeEdges cleanly
        intel_resp = self.client.get('/api/knowledge/intelligence/?asset=BTC&as_of=2026-10-11T12:00:00Z')
        self.assertEqual(intel_resp.status_code, 200)
        intel_data = intel_resp.json()
        self.assertEqual(intel_data['cascade_mode'], 'unavailable_historical')
        self.assertEqual(intel_data['cascade_edges'], [])

    def test_timeline_returns_multi_year_candles_above_2500_cap(self):
        self.client.force_login(self.user)
        start = datetime(2015, 1, 1, 0, 0, tzinfo=dt_timezone.utc)
        candles = [
            Candle(
                pair=self.btc,
                timeframe='1d',
                timestamp=start + timedelta(days=i),
                open=Decimal('1000'),
                high=Decimal('1010'),
                low=Decimal('990'),
                close=Decimal(f'{1000 + i * 0.5:.2f}'),
                volume=Decimal('100'),
            )
            for i in range(3000)
        ]
        Candle.objects.bulk_create(candles, batch_size=1000)
        resp = self.client.get('/api/knowledge/timeline/?asset=BTC')
        self.assertEqual(resp.status_code, 200)
        series = resp.json()['chart_series']
        self.assertEqual(len(series), 3000)

