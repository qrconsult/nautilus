"""Регрессионные тесты поправки DSR на множественность (вариант B, N=776)."""

import json
import os
import tempfile
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.backtest import BacktestEngine
from apps.strategies.dsr import (
    TRIALS_MULTIPLICITY,
    _deflated_sharpe,
    deflated_sharpe_multiplicity,
    effective_dsr,
    quantize_dsr,
)
from apps.strategies.gate import ResearchGate
from apps.strategies.lab_jobs import LabJobManager
from apps.strategies.models import BacktestResult, LabJob, SignalPlanLink
from apps.strategies.pair_rotation import PairRotationService
from apps.strategies.tests import ResearchTestBase


class DsrMathAndValidationTests(SimpleTestCase):
    def _returns(self, n=40):
        return [0.01 if i % 3 else -0.005 for i in range(n)]

    def test_constants_and_golden_values(self):
        self.assertEqual(TRIALS_MULTIPLICITY, 776)
        returns = self._returns(40)
        self.assertAlmostEqual(_deflated_sharpe(returns, 1), 0.9997, places=4)
        self.assertAlmostEqual(
            deflated_sharpe_multiplicity(returns),
            _deflated_sharpe(returns, 776),
            places=8,
        )
        self.assertAlmostEqual(deflated_sharpe_multiplicity(returns), 0.7874, places=4)

    def test_invalid_trials_raise_value_error(self):
        returns = self._returns(30)
        for bad in (0, -1, True, False, 1.5):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    _deflated_sharpe(returns, bad)
        for bad_mult in (0, 1, -5, True, False):
            with self.subTest(bad_mult=bad_mult):
                with self.assertRaises(ValueError):
                    deflated_sharpe_multiplicity(returns, trials=bad_mult)

    def test_zero_variance_fails_closed_for_multiple_trials(self):
        constant = [0.01] * 30
        self.assertEqual(_deflated_sharpe(constant, 1), 1.0)
        self.assertEqual(_deflated_sharpe(constant, 2), 0.0)
        self.assertEqual(_deflated_sharpe(constant, TRIALS_MULTIPLICITY), 0.0)
        self.assertEqual(deflated_sharpe_multiplicity(constant), 0.0)

    def test_quantize_and_effective_dsr_contract(self):
        self.assertIsNone(quantize_dsr(None))
        self.assertIsNone(quantize_dsr(True))
        self.assertIsNone(quantize_dsr(float('nan')))
        self.assertEqual(quantize_dsr(0.95004), Decimal('0.9500'))
        self.assertIsNone(effective_dsr(None))

        legacy = MagicMock(
            deflated_sharpe=Decimal('0.9999'),
            deflated_sharpe_multiplicity=None,
            deflated_sharpe_trials=None,
        )
        self.assertIsNone(effective_dsr(legacy))

        mismatched = MagicMock(
            deflated_sharpe=Decimal('0.9999'),
            deflated_sharpe_multiplicity=Decimal('0.9900'),
            deflated_sharpe_trials=16,
        )
        self.assertIsNone(effective_dsr(mismatched))

        valid = MagicMock(
            deflated_sharpe=Decimal('0.9999'),
            deflated_sharpe_multiplicity=Decimal('0.96824'),
            deflated_sharpe_trials=TRIALS_MULTIPLICITY,
        )
        self.assertEqual(effective_dsr(valid), Decimal('0.9682'))


class ResearchGateMultiplicityTests(ResearchTestBase):
    def _result(self, **kwargs):
        defaults = dict(
            pair=self.pair,
            strategy='trend_breakout',
            timeframe='1d',
            engine_version='wf-v1',
            status='PASSED',
            data_end=self.now,
            oos_net_return_pct=Decimal('5'),
            oos_max_drawdown_pct=Decimal('5'),
            oos_trades=40,
            deflated_sharpe=Decimal('0.9900'),
            deflated_sharpe_multiplicity=Decimal('0.9600'),
            deflated_sharpe_trials=TRIALS_MULTIPLICITY,
            is_oos_positive=True,
        )
        defaults.update(kwargs)
        return BacktestResult.objects.create(**defaults)

    def _settings(self, min_dsr='0.9500'):
        settings = SystemGlobalSettings.get_settings()
        settings.require_research_approval = True
        settings.min_oos_trades = 30
        settings.max_oos_drawdown_pct = Decimal('20')
        settings.min_deflated_sharpe = Decimal(min_dsr)
        settings.research_max_age_days = 180
        settings.save()
        return settings

    def test_historical_row_without_multiplicity_fails_closed_even_when_min_dsr_zero(self):
        settings = self._settings(min_dsr='0')
        res = self._result(
            deflated_sharpe=Decimal('0.9999'),
            deflated_sharpe_multiplicity=None,
            deflated_sharpe_trials=None,
        )
        decision = ResearchGate.evaluate_result(res, settings)
        self.assertFalse(decision.allowed)
        self.assertIn('dsr', decision.reason.lower())
        self.assertIn('требуется пересчёт', decision.reason.lower())

    def test_mismatched_trials_fails_closed(self):
        settings = self._settings(min_dsr='0')
        res = self._result(
            deflated_sharpe_multiplicity=Decimal('0.9900'),
            deflated_sharpe_trials=16,
        )
        decision = ResearchGate.evaluate_result(res, settings)
        self.assertFalse(decision.allowed)
        self.assertIn('требуется пересчёт', decision.reason.lower())

    def test_gate_uses_multiplicity_instead_of_grid_dsr(self):
        settings = self._settings(min_dsr='0.9500')
        blocked = self._result(
            deflated_sharpe=Decimal('0.9933'),
            deflated_sharpe_multiplicity=Decimal('0.8604'),
            deflated_sharpe_trials=TRIALS_MULTIPLICITY,
        )
        dec_blocked = ResearchGate.evaluate_result(blocked, settings)
        self.assertFalse(dec_blocked.allowed)
        self.assertIn('0.8604', dec_blocked.reason)

        allowed = self._result(
            deflated_sharpe=Decimal('0.9993'),
            deflated_sharpe_multiplicity=Decimal('0.9500'),
            deflated_sharpe_trials=TRIALS_MULTIPLICITY,
        )
        dec_allowed = ResearchGate.evaluate_result(allowed, settings)
        self.assertTrue(dec_allowed.allowed, dec_allowed.reason)

    def test_status_for_pair_handles_none_insufficient_and_zero(self):
        self._settings(min_dsr='0.9500')
        self._result(
            deflated_sharpe_multiplicity=None,
            deflated_sharpe_trials=None,
        )
        st_legacy = ResearchGate.status_for_pair(self.pair, strategy='trend_breakout')
        self.assertFalse(st_legacy['allowed'])
        self.assertIsNone(st_legacy['deflated_sharpe'])
        self.assertIn('требуется пересчёт', st_legacy['live_blocked_reason'].lower())

        BacktestResult.objects.all().delete()
        BacktestResult.objects.create(
            pair=self.pair,
            strategy='trend_breakout',
            timeframe='1d',
            status='INSUFFICIENT',
            failure_reason='Недостаточно свечей',
        )
        st_ins = ResearchGate.status_for_pair(self.pair, strategy='trend_breakout')
        self.assertFalse(st_ins['allowed'])
        self.assertIsNone(st_ins['deflated_sharpe'])
        self.assertNotIn('требуется пересчёт', st_ins['reason'].lower())

        BacktestResult.objects.all().delete()
        self._result(
            deflated_sharpe_multiplicity=Decimal('0.0000'),
            deflated_sharpe_trials=TRIALS_MULTIPLICITY,
        )
        st_zero = ResearchGate.status_for_pair(self.pair, strategy='trend_breakout')
        self.assertFalse(st_zero['allowed'])
        self.assertEqual(st_zero['deflated_sharpe'], 0.0)
        self.assertIsNotNone(st_zero['deflated_sharpe'])
        self.assertIn('0.0000', st_zero['live_blocked_reason'])


class PairRotationMultiplicityTests(TestCase):
    def setUp(self):
        user = User.objects.create_user(username='rot-dsr', password='secret')
        self.account = ExchangeAccount.objects.create(
            user=user, name='Bybit', exchange_id='bybit',
            balance_usdt=Decimal('1000.00'), is_testnet=True,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT', base_asset='BTC',
            quote_asset='USDT', is_active=True,
        )

    def test_pair_rotation_rejects_missing_multiplicity_even_at_zero_threshold(self):
        gs = SystemGlobalSettings.get_settings()
        gs.min_deflated_sharpe = Decimal('0')
        gs.research_top_pairs = 2
        gs.save(update_fields=['min_deflated_sharpe', 'research_top_pairs'])

        BacktestResult.objects.create(
            pair=self.pair, strategy='studio_rules', timeframe='4h',
            status='PASSED', oos_net_return_pct=Decimal('25'),
            oos_max_drawdown_pct=Decimal('5'),
            deflated_sharpe=Decimal('0.99'),
            deflated_sharpe_multiplicity=None,
            deflated_sharpe_trials=None,
            engine_version='wf-v1',
        )
        res = PairRotationService.rank(self.account)
        self.assertEqual(res['selected'], [])

    def test_pair_rotation_respects_zero_threshold_when_multiplicity_present(self):
        gs = SystemGlobalSettings.get_settings()
        gs.min_deflated_sharpe = Decimal('0')
        gs.research_top_pairs = 2
        gs.save(update_fields=['min_deflated_sharpe', 'research_top_pairs'])

        BacktestResult.objects.create(
            pair=self.pair, strategy='studio_rules', timeframe='4h',
            status='PASSED', oos_net_return_pct=Decimal('25'),
            oos_max_drawdown_pct=Decimal('5'),
            deflated_sharpe=Decimal('0.99'),
            deflated_sharpe_multiplicity=Decimal('0.1000'),
            deflated_sharpe_trials=TRIALS_MULTIPLICITY,
            engine_version='wf-v1',
        )
        res = PairRotationService.rank(self.account)
        self.assertEqual(res['selected'], ['BTC/USDT'])


class WalkForwardViewsJobsAndAuditDsrTests(ResearchTestBase):
    GRID = [{
        'high_threshold': 0.0003, 'low_threshold': -1.0,
        'sl_pct': 0.01, 'tp_pct': 0.02, 'max_hold_bars': 1,
    }]

    def setUp(self):
        super().setUp()
        self.seed_history(bars=420)
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        self.client.force_login(self.user)

    def test_walk_forward_populates_multiplicity_fields_for_persist_and_memory(self):
        payload = BacktestEngine.run_walk_forward(
            self.pair, strategy='funding_squeeze', train_days=7, test_days=2,
            step_days=2, min_train_bars=50, min_test_bars=10,
            persist=False, store_curves=True, grid=self.GRID,
        )
        self.assertIn('data_fingerprint', payload)
        self.assertIn('deflated_sharpe_multiplicity', payload['metrics'])
        self.assertEqual(
            payload['metrics']['deflated_sharpe_trials'], TRIALS_MULTIPLICITY,
        )

        res = BacktestEngine.run_walk_forward(
            self.pair, strategy='funding_squeeze', train_days=7, test_days=2,
            step_days=2, min_train_bars=50, min_test_bars=10,
            persist=True, store_curves=True, grid=self.GRID,
        )
        self.assertIsNotNone(res.deflated_sharpe_multiplicity)
        self.assertEqual(res.deflated_sharpe_trials, TRIALS_MULTIPLICITY)
        self.assertEqual(
            float(res.deflated_sharpe_multiplicity),
            payload['metrics']['deflated_sharpe_multiplicity'],
        )

    def test_research_view_uses_effective_dsr_and_live_decision(self):
        BacktestResult.objects.create(
            pair=self.pair, strategy='trend_breakout', timeframe='1d',
            engine_version='wf-v1', status='PASSED', is_oos_positive=True,
            oos_trades=40, oos_net_return_pct=Decimal('5'),
            oos_max_drawdown_pct=Decimal('5'), data_end=self.now,
            deflated_sharpe=Decimal('0.9900'),
            deflated_sharpe_multiplicity=None,
            deflated_sharpe_trials=None,
            approved_for_live=True,
        )
        resp = self.client.get(f'/research/?account_id={self.account.id}')
        row = resp.context['results'][0]
        self.assertIsNone(row['deflated_sharpe'])
        self.assertFalse(row['approved_for_live'])
        self.assertNotContains(resp, '0,0000')
        self.assertNotContains(resp, '0.0000')

        BacktestResult.objects.all().delete()
        BacktestResult.objects.create(
            pair=self.pair, strategy='trend_breakout', timeframe='1d',
            engine_version='wf-v1', status='PASSED', is_oos_positive=True,
            oos_trades=40, oos_net_return_pct=Decimal('5'),
            oos_max_drawdown_pct=Decimal('5'), data_end=self.now,
            deflated_sharpe=Decimal('0.5000'),
            deflated_sharpe_multiplicity=Decimal('0.0000'),
            deflated_sharpe_trials=TRIALS_MULTIPLICITY,
            approved_for_live=False,
        )
        resp_zero = self.client.get(f'/research/?account_id={self.account.id}')
        self.assertEqual(resp_zero.context['results'][0]['deflated_sharpe'], Decimal('0.0000'))
        html_zero = resp_zero.content.decode('utf-8')
        self.assertTrue('0,0000' in html_zero or '0.0000' in html_zero)

    def test_lab_job_executor_serializes_effective_dsr(self):
        job = LabJob.objects.create(
            kind='research_wf', account=self.account, pair=None,
            params_json={
                'symbol': self.pair.symbol, 'strategy': 'trend_breakout',
                'timeframe': '4h', 'train_days': 90, 'test_days': 30, 'step_days': 30,
            },
            status='QUEUED', created_by_id=self.user.id,
        )
        fake_legacy = MagicMock(
            id=55, status='PASSED', oos_net_return_pct=2.0, oos_trades=40,
            deflated_sharpe=Decimal('0.99'),
            deflated_sharpe_multiplicity=None,
            deflated_sharpe_trials=None,
            approved_for_live=False, failure_reason='',
        )
        with patch(
            'apps.strategies.backtest.BacktestEngine.run_walk_forward',
            return_value=fake_legacy,
        ):
            LabJobManager._execute_job(job.id)
        job.refresh_from_db()
        self.assertEqual(job.status, 'DONE')
        self.assertIsNone(job.result_json['deflated_sharpe'])

        job2 = LabJob.objects.create(
            kind='research_wf', account=self.account, pair=None,
            params_json={
                'symbol': self.pair.symbol, 'strategy': 'trend_breakout',
                'timeframe': '4h', 'train_days': 90, 'test_days': 30, 'step_days': 30,
            },
            status='QUEUED', created_by_id=self.user.id,
        )
        fake_valid = MagicMock(
            id=56, status='PASSED', oos_net_return_pct=2.0, oos_trades=40,
            deflated_sharpe=Decimal('0.99'),
            deflated_sharpe_multiplicity=Decimal('0.9682'),
            deflated_sharpe_trials=TRIALS_MULTIPLICITY,
            approved_for_live=True, failure_reason='',
        )
        with patch(
            'apps.strategies.backtest.BacktestEngine.run_walk_forward',
            return_value=fake_valid,
        ):
            LabJobManager._execute_job(job2.id)
        job2.refresh_from_db()
        self.assertEqual(job2.status, 'DONE')
        self.assertEqual(job2.result_json['deflated_sharpe'], 0.9682)

    def test_audit_math_reconciles_stored_multiplicity_dsr(self):
        SignalPlanLink.objects.create(
            pair=self.pair, strategy='funding_squeeze', timeframe='1h', priority=0,
        )
        BacktestEngine.run_walk_forward(
            self.pair, strategy='funding_squeeze', timeframe='1h',
            train_days=7, test_days=2, step_days=2,
            min_train_bars=50, min_test_bars=10, persist=True, store_curves=True,
        )
        out_path = os.path.join(tempfile.mkdtemp(), 'audit_reconcile.md')
        call_command('audit_math', '--limit', '1', '--iterations', '20', '--out', out_path)
        with open(out_path, encoding='utf-8') as fh:
            text = fh.read()
        self.assertNotIn('расхождение DSR', text)
        self.assertNotIn('требуется пересчёт', text)
