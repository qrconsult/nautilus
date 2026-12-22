"""Comprehensive cross-page wiring, selector contract, permission, and Signals Radar QA tests."""

from __future__ import annotations

import json
import tempfile
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings, UserTradingProfile
from apps.decision.rag import KnowledgeRAGService
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.execution.models import Position, TradeProposal
from apps.execution.services import ExecutionEngine
from apps.market_data.models import Candle, CarrySnapshot, DerivativesMetric
from apps.market_data.patterns import TF_SECONDS
from apps.risk.models import RiskSettings
from apps.risk.services import RiskManager
from apps.strategies.backtest import BacktestEngine
from apps.strategies.gate import ResearchGate
from apps.strategies.models import BacktestResult
from apps.strategies.resolver import evaluate_active_strategy


def _seed_candles(pair: TradingPair, timeframe: str = '4h', count: int = 240, *, breakout_long: bool = False):
    step_hours = {'15m': 0.25, '1h': 1, '4h': 4, '12h': 12, '1d': 24}[timeframe]
    end = timezone.now().replace(minute=0, second=0, microsecond=0) - timedelta(hours=step_hours * 2)
    start = end - timedelta(hours=step_hours * count)
    price = 100.0
    rows = []
    for i in range(count):
        ts = start + timedelta(hours=step_hours * i)
        if breakout_long and i >= count - 2:
            o = price
            c = price * 1.06
        else:
            drift = 0.25 if (i % 5) < 3 else -0.15
            o = price
            c = max(10.0, price + drift)
        h = max(o, c) * 1.005
        l = min(o, c) * 0.995
        rows.append(Candle(
            pair=pair,
            timeframe=timeframe,
            timestamp=ts,
            open=Decimal(f"{o:.4f}"),
            high=Decimal(f"{h:.4f}"),
            low=Decimal(f"{l:.4f}"),
            close=Decimal(f"{c:.4f}"),
            volume=Decimal("1000.00"),
        ))
        price = c
    Candle.objects.bulk_create(rows)


class CrossPageWiringQATests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username="qa_admin", password="pw", is_staff=True)
        UserTradingProfile.objects.create(
            user=self.admin, has_completed_onboarding=True, trading_mode='PAPER',
            custom_api_key="sk-secret-do-not-leak-999",
        )
        self.trader = User.objects.create_user(username="qa_trader", password="pw", is_staff=False)
        UserTradingProfile.objects.create(
            user=self.trader, has_completed_onboarding=True, trading_mode='PAPER',
        )

        self.acc_admin = ExchangeAccount.objects.create(
            user=self.admin, name="Admin Bybit", exchange_id="bybit",
            balance_usdt=Decimal("4000.00"), is_testnet=True, is_active=True,
            api_key="adm-key-secret", api_secret="adm-sec-secret",
        )
        self.acc_admin_2 = ExchangeAccount.objects.create(
            user=self.admin, name="Admin OKX", exchange_id="okx",
            balance_usdt=Decimal("2500.00"), is_testnet=False, is_active=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.acc_admin, symbol="BTC/USDT:USDT", base_asset="BTC",
            quote_asset="USDT", min_notional=Decimal("5.0"), is_active=True,
        )
        self.pair_inactive = TradingPair.objects.create(
            exchange=self.acc_admin, symbol="DOGE/USDT:USDT", base_asset="DOGE",
            quote_asset="USDT", min_notional=Decimal("5.0"), is_active=False,
        )

        self.acc_trader = ExchangeAccount.objects.create(
            user=self.trader, name="Trader Bybit", exchange_id="bybit",
            balance_usdt=Decimal("1500.00"), is_testnet=False, is_active=True,
        )
        self.trader_pair = TradingPair.objects.create(
            exchange=self.acc_trader, symbol="ETH/USDT:USDT", base_asset="ETH",
            quote_asset="USDT", min_notional=Decimal("5.0"), is_active=True,
        )

        RiskSettings.objects.create(
            name="QA Policy", is_active=True,
            max_risk_per_trade_pct=Decimal("1.5"), max_position_pct=Decimal("50.0"),
            max_leverage=3, max_open_positions=5,
        )
        for tf in ('1h', '4h', '12h', '1d'):
            _seed_candles(self.pair, tf, 220, breakout_long=(tf == '4h'))
        DerivativesMetric.objects.create(
            pair=self.pair, timestamp=timezone.now(),
            mark_price=Decimal("150.00"), funding_rate=Decimal("0.0001"),
            open_interest=Decimal("1000000"),
        )

    def test_all_pages_render_and_propagate_account_without_secret_leaks(self):
        pages = (
            '/', '/terminal/', '/overview/', '/signals/', '/advisor/',
            '/knowledge/', '/strategies/', '/carry/', '/arbitrage/',
            '/research/', '/agents/', '/profile/settings/',
        )
        for user in (self.admin, self.trader):
            self.client.force_login(user)
            acc_id = self.acc_admin.id if user.is_staff else self.acc_trader.id
            for path in pages:
                resp = self.client.get(f"{path}?account_id={acc_id}")
                self.assertEqual(resp.status_code, 200, msg=f"{path} failed for {user.username}")
                html = resp.content.decode('utf-8', 'replace')
                self.assertNotIn("sk-secret-do-not-leak-999", html)
                self.assertNotIn("adm-key-secret", html)
                if path not in ('/', '/terminal/'):
                    self.assertIn('id="globalAccountSwitcher"', html, msg=f"Missing switcher on {path}")
                self.assertIn(f'/profile/settings/?account_id={acc_id}', html, msg=f"Settings link missing account_id on {path}")

        # Onboarding page: uses fixed .mode-option selector and hides LIVE from non-staff
        self.client.force_login(self.trader)
        with override_settings(SINGLE_ADMIN_MODE=False):
            ob_trader = self.client.get('/onboarding/').content.decode('utf-8', 'replace')
            self.assertIn('.mode-option', ob_trader)
            self.assertNotIn('value="LIVE"', ob_trader)
        self.client.force_login(self.admin)
        ob_admin = self.client.get('/onboarding/').content.decode('utf-8', 'replace')
        self.assertIn('value="LIVE"', ob_admin)

    def test_12h_timeframe_supported_end_to_end(self):
        self.assertIn('12h', TF_SECONDS)
        self.assertEqual(TF_SECONDS['12h'], 43200)

        self.client.force_login(self.admin)
        resp = self.client.post(
            '/api/terminal/preferences/',
            data=json.dumps({'timeframe': '12h'}),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['preferences']['timeframe'], '12h')

        # Advisor UI & backend support 12h
        adv_html = self.client.get(f"/advisor/?account_id={self.acc_admin.id}").content.decode('utf-8', 'replace')
        self.assertIn('value="12h"', adv_html)
        from apps.decision.advisor import NautilusAdvisorService
        with patch.object(
            NautilusAdvisorService, 'get_config',
            return_value={'backend': 'quant_local', 'reasoning_effort': 'medium', 'show_reasoning': True, 'system_prompt': ''},
        ):
            ans = NautilusAdvisorService.ask(
                "Что по BTC на 12h?", account=self.acc_admin, symbol="BTC/USDT:USDT",
                timeframe="12h", save_history=False, user=self.admin,
            )
            self.assertEqual(ans['timeframe'], '12h')

        from apps.core.runtime_manager import RuntimeServiceManager
        with patch('apps.core.runtime_manager.call_command'), \
             patch('apps.core.runtime_manager.threading.Thread') as mock_th:
            mock_th.return_value.start.return_value = None
            st = RuntimeServiceManager.start_history_sync(days=30, timeframe='12h', symbols=['BTC/USDT:USDT'])
            self.assertIn('running', st)
            with RuntimeServiceManager._lock:
                RuntimeServiceManager._state['sync_history']['running'] = False

    def test_strategy_studio_bidirectional_sync_across_terminal_signals_advisor_scheduler(self):
        with tempfile.TemporaryDirectory() as tmp:
            studio_file = Path(tmp) / 'studio.json'
            with patch('apps.strategies.studio._studio_path', return_value=studio_file):
                self.client.force_login(self.admin)

                # 1. Activate built-in preset -> updates SystemGlobalSettings.strategy_mode
                r_builtin = self.client.post(
                    '/api/studio/strategies/',
                    data=json.dumps({'action': 'activate', 'id': 'preset_trend_breakout'}),
                    content_type='application/json',
                )
                self.assertEqual(r_builtin.status_code, 200)
                self.assertEqual(SystemGlobalSettings.get_settings().strategy_mode, 'TREND_BREAKOUT')

                # 2. Save & activate custom Studio strategy -> switches global mode to STUDIO_ACTIVE
                r_save = self.client.post(
                    '/api/studio/strategies/',
                    data=json.dumps({
                        'action': 'save',
                        'strategy': {
                            'name': 'QA Custom RSI',
                            'timeframe': '4h',
                            'min_votes': 1,
                            'rules': {
                                'ema_trend': {'enabled': False, 'period': 200},
                                'supertrend': {'enabled': False, 'period': 11, 'mult': 2.0},
                                'rsi': {'enabled': True, 'period': 14, 'oversold': 80, 'overbought': 99},
                                'rag_arbiter': {'enabled': False},
                            },
                        },
                    }),
                    content_type='application/json',
                )
                self.assertEqual(r_save.status_code, 200)
                custom_id = r_save.json()['strategy']['id']

                r_act = self.client.post(
                    '/api/studio/strategies/',
                    data=json.dumps({'action': 'activate', 'id': custom_id}),
                    content_type='application/json',
                )
                self.assertEqual(r_act.status_code, 200)
                self.assertEqual(r_act.json()['strategy_mode'], 'STUDIO_ACTIVE')
                self.assertEqual(SystemGlobalSettings.get_settings().strategy_mode, 'STUDIO_ACTIVE')

                # Resolver returns source='studio' even when explicit strategy_mode='STUDIO_ACTIVE'
                sig = evaluate_active_strategy(self.pair, self.acc_admin, SystemGlobalSettings.get_settings(), timeframe='4h', strategy_mode='STUDIO_ACTIVE')
                self.assertEqual(sig['source'], 'studio')
                self.assertEqual(sig['strategy_label'], 'QA Custom RSI')
                self.assertIsNotNone(sig.get('signal_at'))

                # ResearchGate binds a studio_rules result to the active recipe
                # hash: a walk-forward of another recipe must not unlock LIVE.
                from apps.strategies.studio import (
                    StrategyStudioService, config_hash as recipe_hash,
                )

                active_cfg = StrategyStudioService.get_active_strategy()
                self.assertIsNotNone(active_cfg)
                self.assertEqual(recipe_hash(active_cfg), active_cfg['config_hash'])
                BacktestResult.objects.create(
                    pair=self.pair, strategy='studio_rules', status='PASSED',
                    engine_version=ResearchGate.ENGINE_VERSION,
                    params={'config_hash': 'stale-recipe-hash'},
                )
                gate = ResearchGate.evaluate(
                    self.pair, SystemGlobalSettings.get_settings(),
                    strategy=ResearchGate.strategy_for_mode('STUDIO_ACTIVE'),
                )
                self.assertFalse(gate.allowed)
                self.assertIn('хэш', gate.reason.lower())
                self.assertNotIn('Нет ни одного бэктеста', gate.reason)

                # BacktestEngine rejects unknown strategies instead of silently running funding_squeeze
                with self.assertRaises(ValueError):
                    BacktestEngine.simulate([], [], {}, strategy='nonexistent_strategy_xyz')

                # Signals Desk set_strategy_mode -> syncs Studio preset back
                self.client.post('/signals/', {
                    'action': 'set_strategy_mode',
                    'account_id': self.acc_admin.id,
                    'scan_strategy': 'TRIPLE_SUPERTREND',
                })
                self.assertEqual(SystemGlobalSettings.get_settings().strategy_mode, 'TRIPLE_SUPERTREND')
                self.assertEqual(StrategyStudioService.get_active_strategy()['id'], 'preset_triple_st')

    def test_signals_desk_cached_radar_mtf_timestamp_is_read_only(self):
        from apps.strategies.snapshots import RadarSnapshotService

        self.client.force_login(self.admin)
        gs = SystemGlobalSettings.get_settings()
        gs.strategy_mode = 'TREND_BREAKOUT'
        gs.save(update_fields=['strategy_mode'])

        snap, = RadarSnapshotService.refresh_for_account(
            self.acc_admin, pairs=[self.pair], strategy_modes={'TREND_BREAKOUT'}, global_settings=gs,
        )
        snap.scan_payload.update(action='LONG', timeframe='4h', strategy='trend_breakout',
                                 signal_at=(timezone.now() - timedelta(hours=4)).isoformat())
        snap.save(update_fields=['scan_payload'])

        resp = self.client.get(f"/signals/?account_id={self.acc_admin.id}&radar_tf=ALL&radar_strategy=TREND_BREAKOUT")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode('utf-8', 'replace')
        # Multi-TF strip & explanation rendered
        self.assertIn('Сигнал, время и оценка 1h → 24h', html)
        self.assertIn('Подробно по ТФ (1h–24h)', html)

        # Radar ideas must stay read-only, including on a POST from an old page.
        live_scans = resp.context['live_scans']
        btc_row = next(r for r in live_scans if r['pair'].symbol == 'BTC/USDT:USDT')
        self.assertEqual(len(btc_row['tf_matrix']), 4)
        self.assertTrue(bool(btc_row['signal_at_display']))

        self.assertGreaterEqual(resp.context['radar_counts']['radar_only'], 1)
        mat = self.client.post('/signals/', {
            'action': 'materialize_all_radar_signals',
            'account_id': self.acc_admin.id,
            'radar_tf': 'ALL',
            'radar_strategy': 'TREND_BREAKOUT',
            'side_filter': 'BOTH',
        })
        self.assertEqual(mat.status_code, 302)
        self.assertFalse(TradeProposal.objects.filter(account=self.acc_admin, pair=self.pair).exists())

        # enable_signals_mode preserves MODERATE_TREND & CARRY_ONLY
        for kept_mode in ('MODERATE_TREND', 'CARRY_ONLY'):
            gs.strategy_mode = kept_mode
            gs.save(update_fields=['strategy_mode'])
            self.client.post('/signals/', {
                'action': 'enable_signals_mode',
                'account_id': self.acc_admin.id,
            })
            gs.refresh_from_db()
            self.assertEqual(gs.strategy_mode, kept_mode)

    def test_terminal_seed_pool_and_inactive_pair_chart_and_overview_close_position(self):
        self.client.force_login(self.admin)

        # 1. seed_liquid_pool without symbol succeeds (previously failed 400)
        seed_resp = self.client.post(
            '/api/terminal/watchlist/',
            data=json.dumps({'action': 'seed_liquid_pool', 'account_id': self.acc_admin.id, 'limit': 4}),
            content_type='application/json',
        )
        self.assertEqual(seed_resp.status_code, 200)
        self.assertTrue(seed_resp.json()['ok'])

        # 2. Chart works even for an inactive docked position pair
        self.pair_inactive.refresh_from_db()
        self.pair_inactive.is_active = False
        self.pair_inactive.save(update_fields=['is_active'])
        _seed_candles(self.pair_inactive, '4h', 40)
        chart_resp = self.client.get(
            f"/api/terminal/chart/?account_id={self.acc_admin.id}&symbol=DOGE/USDT:USDT&timeframe=4h&fetch=0"
        )
        self.assertEqual(chart_resp.status_code, 200)
        self.assertTrue(chart_resp.json()['ok'])
        self.assertFalse(chart_resp.json()['is_active'])

        # 3. Overview close_position closes position & redirects to /overview/, NOT /
        pos = ExecutionEngine.open_position(
            account=self.acc_admin, pair=self.pair, side='LONG',
            size_usd=Decimal('200.00'), entry_price=Decimal('100.00'),
            stop_loss_price=Decimal('95.00'), mode='PAPER',
        )
        ov_resp = self.client.post('/overview/', {
            'action': 'close_position',
            'account_id': self.acc_admin_2.id,  # ensure it tests explicit account_id first, or acc_admin
        })
        self.assertEqual(ov_resp.status_code, 302)
        self.assertTrue(ov_resp['Location'].startswith('/overview/?account_id='))

        ov_close = self.client.post('/overview/', {
            'action': 'close_position',
            'account_id': self.acc_admin.id,
            'position_id': pos.id,
        })
        self.assertEqual(ov_close.status_code, 302)
        self.assertTrue(ov_close['Location'].startswith(f'/overview/?account_id={self.acc_admin.id}'))
        pos.refresh_from_db()
        self.assertEqual(pos.status, 'CLOSED')

    def test_carry_research_and_user_settings_flows(self):
        self.client.force_login(self.admin)

        # Carry PRG redirect preserves account_id
        c_resp = self.client.post('/carry/', {
            'action': 'refresh_carry',
            'account_id': self.acc_admin_2.id,
        })
        self.assertEqual(c_resp.status_code, 302)
        self.assertIn(f'account_id={self.acc_admin_2.id}', c_resp['Location'])
        self.assertIn('job_id=', c_resp['Location'])

        # Research preserves account_id + cs_lookback + cs_top_k
        r_resp = self.client.post('/research/', {
            'action': 'run_backtest',
            'account_id': self.acc_admin.id,
            'symbol': 'BTC/USDT:USDT',
            'strategy': 'moderate_trend',
            'timeframe': '4h',
            'train_days': 'abc',  # invalid int should NOT 500
            'cs_lookback': '21',
            'cs_top_k': '5',
        })
        self.assertEqual(r_resp.status_code, 302)
        self.assertIn(f'account_id={self.acc_admin.id}', r_resp['Location'])
        self.assertIn('cs_lookback=21', r_resp['Location'])
        self.assertIn('cs_top_k=5', r_resp['Location'])

        # Profile settings manages deposit, risk, API keys & Telegram cleanly
        s_resp = self.client.post('/profile/settings/', {
            'action': 'update_account_risk',
            'account_id': self.acc_admin.id,
            'balance_usdt': '6500.50',
            'max_risk_per_trade_pct': '2.0',
            'max_leverage': '4',
            'max_open_positions': '6',
        })
        self.assertEqual(s_resp.status_code, 302)
        self.acc_admin.refresh_from_db()
        self.assertEqual(self.acc_admin.balance_usdt, Decimal('6500.50'))
        self.assertEqual(RiskManager.get_active_policy().max_risk_per_trade_pct, Decimal('2.00'))

    def test_permissions_isolation_and_bad_input_guards(self):
        # Non-staff blocked from global endpoints & Studio & /signals/ global mutators
        self.client.force_login(self.trader)
        for act in ('enable_signals_mode', 'set_strategy_mode', 'save_telegram', 'test_telegram'):
            before_mode = SystemGlobalSettings.get_settings().strategy_mode
            resp = self.client.post('/signals/', {
                'action': act,
                'account_id': self.acc_trader.id,
                'scan_strategy': 'AUTO',
            })
            self.assertEqual(resp.status_code, 302)
            self.assertEqual(SystemGlobalSettings.get_settings().strategy_mode, before_mode)

        studio_post = self.client.post(
            '/api/studio/strategies/',
            data=json.dumps({'action': 'activate', 'id': 'preset_triple_st'}),
            content_type='application/json',
        )
        self.assertEqual(studio_post.status_code, 403)

        # Advisor Telegram button hidden from non-staff
        adv_trader = self.client.get(f"/advisor/?account_id={self.acc_trader.id}").content.decode('utf-8', 'replace')
        self.assertNotIn('id="tgAdvToggleBtn"', adv_trader)

        # Non-staff with SINGLE_ADMIN_MODE=False cannot store trade_mode='LIVE' in preferences
        with override_settings(SINGLE_ADMIN_MODE=False):
            pref = self.client.post(
                '/api/terminal/preferences/',
                data=json.dumps({'trade_mode': 'LIVE'}),
                content_type='application/json',
            )
            self.assertEqual(pref.status_code, 200)
            self.assertNotEqual(pref.json()['preferences']['trade_mode'], 'LIVE')

        # Cross-user candle isolation when account_id omitted
        candle_resp = self.client.get('/api/candles/?symbol=BTC/USDT:USDT&timeframe=4h')
        self.assertEqual(candle_resp.status_code, 404)

        # Cross-user Knowledge note deletion isolation
        with tempfile.TemporaryDirectory() as tmp:
            with patch('apps.decision.rag._memory_root', return_value=Path(tmp)):
                admin_note = KnowledgeRAGService.add_note(
                    title="Admin Secret Note", body="Top secret thesis", category="thesis",
                    user_id=self.admin.id,
                )
                del_resp = self.client.post(
                    '/api/knowledge/note/',
                    data=json.dumps({'action': 'delete', 'note_id': admin_note['id']}),
                    content_type='application/json',
                )
                self.assertEqual(del_resp.status_code, 404)

        # Non-int IDs & bad JSON payloads never raise 500
        self.assertEqual(
            self.client.post('/overview/', {'action': 'close_position', 'position_id': 'not-an-int'}).status_code,
            302,
        )
        self.assertEqual(
            self.client.post('/signals/', {'action': 'take_signal', 'proposal_id': 'abc'}).status_code,
            302,
        )
        self.assertEqual(
            self.client.post(
                '/api/terminal/action/',
                data=json.dumps({'action': 'take_signal', 'proposal_id': 'bad'}),
                content_type='application/json',
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.post(
                '/api/arbitrage/scan/',
                data=json.dumps({'exchanges': {'bad': 1}, 'symbols': 123}),
                content_type='application/json',
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.get(f'/research/?account_id=abc&cs_lookback=bad&cs_top_k=xyz').status_code,
            200,
        )

    def test_lab_pages_expose_data_as_of(self):
        self.client.force_login(self.admin)
        for url in ('/strategies/', '/carry/', '/arbitrage/', '/research/'):
            resp = self.client.get(url + '?account_id=1')
            self.assertContains(resp, 'Данные:')
            self.assertIn('data_as_of', resp.context)
            self.assertIsInstance(resp.context['freshness_warning'], str)

    def test_lab_pages_honest_labels_and_stale_badge(self):
        self.client.force_login(self.admin)
        old = timezone.now() - timedelta(days=3)
        # Carry reads live DerivativesMetric rows now; a stale metric must
        # produce the badge (a CarrySnapshot is no longer the source).
        DerivativesMetric.objects.filter(pair=self.pair).update(timestamp=old)
        BacktestResult.objects.create(pair=self.pair, strategy='moderate_trend')
        BacktestResult.objects.filter(pair=self.pair).update(created_at=old)

        carry = self.client.get(f'/carry/?account_id={self.acc_admin.id}')
        research = self.client.get(f'/research/?account_id={self.acc_admin.id}')
        self.assertContains(carry, 'устарело')
        self.assertContains(research, 'устарело')
        self.assertTrue(carry.context['freshness_warning'])
        self.assertTrue(research.context['freshness_warning'])

        studio = self.client.get('/strategies/?account_id=1')
        self.assertContains(studio, 'проверка на 500 свечах')
        arb = self.client.get('/arbitrage/?account_id=1')
        self.assertContains(arb, 'нетто без вывода/перевода')

    def test_non_staff_does_not_see_studio_job_card(self):
        self.client.force_login(self.trader)
        resp = self.client.get('/strategies/?account_id=1')
        self.assertNotContains(resp, 'job-progress')

        # The same card must remain available to staff: this is a visibility
        # guard, not removal of the walk-forward status.
        self.client.force_login(self.admin)
        staff_resp = self.client.get('/strategies/?account_id=1')
        self.assertContains(staff_resp, 'job-progress')

    def test_lab_ui_display_hooks(self):
        self.client.force_login(self.admin)
        full_job_id = '12345678-1234-5678-1234-567812345678'
        carry = self.client.get(
            f'/carry/?account_id={self.acc_admin.id}&job_id={full_job_id}'
        )
        carry_html = carry.content.decode('utf-8', 'replace')
        self.assertContains(carry, 'доля первой пары')
        self.assertNotIn(full_job_id, carry_html)
        self.assertIn(full_job_id[:8], carry_html)
        # ISO stays in the DOM/API; only the visible label is localised.
        self.assertIn('data-as-of=', carry_html)
        self.assertIn('js-as-of-display', carry_html)

        research = self.client.get(f'/research/?account_id={self.acc_admin.id}')
        research_html = research.content.decode('utf-8', 'replace')
        self.assertIn('data-as-of=', research_html)
        self.assertIn('js-as-of-display', research_html)

        studio = self.client.get('/strategies/?account_id=1')
        studio_html = studio.content.decode('utf-8', 'replace')
        for html in (studio_html, research_html):
            self.assertIn('POLL_TIMEOUT_MS', html)
            self.assertIn('pagehide', html)


class LabPageFreshnessSourceTests(TestCase):
    """Подписи давности читают тот же аккаунтный источник, что и таблицы."""

    def setUp(self):
        self.user_a = User.objects.create_user(username='fresh_a', password='pw')
        self.user_b = User.objects.create_user(username='fresh_b', password='pw')
        UserTradingProfile.objects.create(user=self.user_a, has_completed_onboarding=True)
        UserTradingProfile.objects.create(user=self.user_b, has_completed_onboarding=True)
        self.acc_a = ExchangeAccount.objects.create(
            user=self.user_a, name='Fresh A', exchange_id='bybit',
            balance_usdt=Decimal('1000.00'), is_active=True,
        )
        self.acc_b = ExchangeAccount.objects.create(
            user=self.user_b, name='Fresh B', exchange_id='okx',
            balance_usdt=Decimal('1000.00'), is_active=True,
        )
        self.pair_a = TradingPair.objects.create(
            exchange=self.acc_a, symbol='BTC/USDT:USDT', base_asset='BTC',
            quote_asset='USDT', is_active=True,
        )
        self.pair_b = TradingPair.objects.create(
            exchange=self.acc_b, symbol='ETH/USDT:USDT', base_asset='ETH',
            quote_asset='USDT', is_active=True,
        )

    @staticmethod
    def _metric(pair, timestamp):
        return DerivativesMetric.objects.create(
            pair=pair, timestamp=timestamp,
            mark_price=Decimal('101.00'), spot_price=Decimal('100.00'),
            funding_rate=Decimal('0.0001'), open_interest=Decimal('1000'),
        )

    @staticmethod
    def _snapshot(pair, timestamp):
        return CarrySnapshot.objects.create(
            pair=pair, timestamp=timestamp,
            funding_rate=Decimal('0.0001'), gross_apr_pct=Decimal('1'),
            net_apr_pct=Decimal('1'), fee_drag_pct=Decimal('0.1'),
            funding_30d_apr_pct=Decimal('1'), negative_funding_share_pct=Decimal('0'),
            capital_split_pct=Decimal('50'), sample_days=Decimal('30'),
            is_actionable=False, note='',
        )

    def test_carry_as_of_uses_account_metrics_not_global_snapshots(self):
        now = timezone.now()
        own_ts = now - timedelta(minutes=2)
        foreign_ts = now - timedelta(minutes=1)
        self._metric(self.pair_a, own_ts)
        self._metric(self.pair_b, foreign_ts)
        # Both snapshots are misleading: the own one is ancient, while the
        # foreign one is the global maximum but belongs to another account.
        self._snapshot(self.pair_a, now - timedelta(days=10))
        self._snapshot(self.pair_b, now)

        self.client.force_login(self.user_a)
        resp = self.client.get(f'/carry/?account_id={self.acc_a.id}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['data_as_of'], own_ts.isoformat())
        self.assertFalse(resp.context['freshness_warning'])
        row = resp.context['rows'][0]
        self.assertIsNotNone(row['price_age_minutes'])
        self.assertLess(row['price_age_minutes'], 5)
        html = resp.content.decode('utf-8', 'replace')
        self.assertIn(own_ts.isoformat(), html)
        self.assertNotIn(foreign_ts.isoformat(), html)

    def test_carry_as_of_flags_stale_account_metric(self):
        old = timezone.now() - timedelta(days=3)
        self._metric(self.pair_a, old)
        self.client.force_login(self.user_a)
        resp = self.client.get(f'/carry/?account_id={self.acc_a.id}')
        self.assertEqual(resp.context['data_as_of'], old.isoformat())
        self.assertTrue(resp.context['freshness_warning'])
        self.assertContains(resp, 'устарело')

    def test_research_as_of_is_scoped_to_account_history(self):
        old = timezone.now() - timedelta(days=3)
        own = BacktestResult.objects.create(pair=self.pair_a, strategy='moderate_trend')
        BacktestResult.objects.filter(id=own.id).update(created_at=old)
        foreign = BacktestResult.objects.create(pair=self.pair_b, strategy='moderate_trend')

        self.client.force_login(self.user_a)
        resp = self.client.get(f'/research/?account_id={self.acc_a.id}')
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context['data_as_of'], old.isoformat())
        self.assertTrue(resp.context['freshness_warning'])
        self.assertContains(resp, 'устарело')
        self.assertNotIn(foreign.created_at.isoformat(), resp.content.decode('utf-8', 'replace'))

    def test_age_days_never_negative_for_future_data_end(self):
        BacktestResult.objects.create(
            pair=self.pair_a, strategy='moderate_trend',
            data_end=timezone.now() + timedelta(days=2),
        )
        self.client.force_login(self.user_a)
        resp = self.client.get(f'/research/?account_id={self.acc_a.id}')
        self.assertEqual(resp.status_code, 200)
        results = resp.context['results']
        self.assertTrue(results)
        self.assertGreaterEqual(results[0]['age_days'], 0)
