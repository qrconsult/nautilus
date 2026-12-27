import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.strategies.lab_jobs import LabJobManager
from apps.strategies.models import LabJob


class LabJobManagerTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='lab-jobs-user', password='pw')
        self.other_user = User.objects.create_user(username='lab-jobs-other', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Lab Paper', exchange_id='bybit',
        )
        self.foreign_account = ExchangeAccount.objects.create(
            user=self.other_user, name='Foreign Paper', exchange_id='bybit',
        )
        self.pair = TradingPair.objects.create(
            symbol='BTC/USDT:USDT', exchange=self.account, base_asset='BTC', quote_asset='USDT',
        )

    def test_enqueue_requires_user_id(self):
        with self.assertRaises(TypeError):
            LabJobManager.enqueue_or_reuse(kind='carry_scan', account=self.account, params={})

    def test_execute_validates_params_before_dispatch(self):
        job = LabJob.objects.create(
            kind='carry_scan', account=self.account, status='QUEUED',
            params_json='not-a-dict', created_by_id=self.user.id,
        )
        with patch('apps.strategies.carry.CarryAnalyzer.scan') as mock_scan:
            with self.assertRaises(ValueError):
                LabJobManager._execute(job)
        mock_scan.assert_not_called()

    def test_enqueue_or_reuse_is_single_flight_and_rejects_foreign_account(self):
        job1, reused1 = LabJobManager.enqueue_or_reuse(kind='research_wf', account=self.account, params={'strategy': 'trend_breakout'}, user_id=self.user.id)
        job2, reused2 = LabJobManager.enqueue_or_reuse(kind='research_wf', account=self.account, params={'strategy': 'trend_breakout'}, user_id=self.user.id)
        assert reused2 is True and job2.id == job1.id
        with self.assertRaises(PermissionError):
            LabJobManager.enqueue_or_reuse(kind='research_wf', account=self.foreign_account, params={}, user_id=self.user.id)

    def test_run_sync_stub_finishes_with_ok_result(self):
        job, reused = LabJobManager.enqueue_or_reuse(
            kind='carry_scan', account=self.account, pair=self.pair,
            params={'window': 30}, user_id=self.user.id, run_sync=True,
        )
        self.assertFalse(reused)
        job.refresh_from_db()
        self.assertEqual(job.status, 'DONE')
        self.assertEqual(job.progress_pct, 100)
        self.assertTrue(job.result_json['ok'])
        self.assertIn('rows', job.result_json)
        self.assertIn('actionable', job.result_json)
        self.assertIsNotNone(job.finished_at)

    def test_stale_active_job_is_failed_before_reuse(self):
        old_job, _ = LabJobManager.enqueue_or_reuse(
            kind='arb_scan', account=self.account, params={'threshold': 0.5},
            user_id=self.user.id,
        )
        stale_time = timezone.now() - timedelta(minutes=31)
        LabJob.objects.filter(id=old_job.id).update(status='RUNNING', updated_at=stale_time)
        new_job, reused = LabJobManager.enqueue_or_reuse(
            kind='arb_scan', account=self.account, params={'threshold': 0.5},
            user_id=self.user.id,
        )
        self.assertFalse(reused)
        self.assertNotEqual(new_job.id, old_job.id)
        old_job.refresh_from_db()
        self.assertEqual(old_job.status, 'FAILED')
        self.assertEqual(old_job.stage, 'stale')

    def test_serialize_exposes_polling_contract(self):
        job, _ = LabJobManager.enqueue_or_reuse(
            kind='research_wf', account=self.account, params={'strategy': 'trend_breakout'},
            user_id=self.user.id, run_sync=True,
        )
        data = LabJobManager.serialize(job)
        self.assertEqual(
            set(data),
            {'id', 'kind', 'status', 'stage', 'progress_pct', 'result', 'error_text',
             'started_at', 'updated_at', 'finished_at'},
        )
        self.assertEqual(data['id'], str(job.id))
        self.assertEqual(data['kind'], 'research_wf')
        self.assertEqual(data['status'], 'DONE')
        self.assertEqual(data['result'], {'ok': True})
        self.assertIsInstance(data['progress_pct'], int)


class LabJobsApiTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='lab-api-user', password='pw')
        self.other_user = User.objects.create_user(username='lab-api-other', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Lab Paper', exchange_id='bybit',
        )
        self.client.force_login(self.user)

    def test_requires_login(self):
        self.client.logout()
        response = self.client.get('/api/lab/jobs/')
        self.assertEqual(response.status_code, 302)

    def test_get_job_by_id_and_enqueue_via_post(self):
        job, _ = LabJobManager.enqueue_or_reuse(
            kind='research_wf', account=self.account, params={'strategy': 'trend_breakout'},
            user_id=self.user.id, run_sync=True,
        )
        response = self.client.get('/api/lab/jobs/', {'job_id': str(job.id)})
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['job']['id'], str(job.id))
        self.assertEqual(payload['job']['result'], {'ok': True})

        response = self.client.post(
            '/api/lab/jobs/',
            data=json.dumps({
                'action': 'enqueue',
                'kind': 'carry_scan',
                'account_id': self.account.id,
                'params': {'window': 30},
            }),
            content_type='application/json',
        )
        self.assertIn(response.status_code, (200, 202))
        payload = json.loads(response.content)
        self.assertTrue(payload['ok'])
        created = LabJob.objects.filter(id=payload['job_id']).first()
        self.assertIsNotNone(created)
        self.assertEqual(created.kind, 'carry_scan')
        self.assertEqual(created.created_by_id, self.user.id)

    def test_get_foreign_job_is_not_found(self):
        foreign_account = ExchangeAccount.objects.create(
            user=self.other_user, name='Foreign Paper', exchange_id='bybit',
        )
        job, _ = LabJobManager.enqueue_or_reuse(
            kind='research_wf', account=foreign_account, params={},
            user_id=self.other_user.id, run_sync=True,
        )
        response = self.client.get('/api/lab/jobs/', {'job_id': str(job.id)})
        self.assertEqual(response.status_code, 404)

    def test_get_malformed_job_id_is_not_found(self):
        response = self.client.get('/api/lab/jobs/', {'job_id': 'not-a-uuid'})
        self.assertEqual(response.status_code, 404)
        self.assertFalse(json.loads(response.content)['ok'])

    def _post_scheduler_once(self):
        return self.client.post(
            '/api/lab/jobs/',
            data=json.dumps({
                'action': 'enqueue',
                'kind': 'scheduler_once',
                'account_id': self.account.id,
                'params': {},
            }),
            content_type='application/json',
        )

    def test_scheduler_once_rejected_while_external_worker_active(self):
        self.user.is_staff = True
        self.user.save(update_fields=['is_staff'])
        with patch(
            'apps.core.runtime_manager.RuntimeServiceManager.external_scheduler_active',
            return_value=True,
        ):
            response = self._post_scheduler_once()
        self.assertEqual(response.status_code, 409)
        self.assertFalse(json.loads(response.content)['ok'])

    def test_scheduler_once_is_staff_only(self):
        response = self._post_scheduler_once()
        self.assertEqual(response.status_code, 403)
        self.assertFalse(json.loads(response.content)['ok'])


class SchedulerOnceVerdictHookTests(TestCase):
    """Разовый цикл из лаборатории тоже зовёт теневой проход вердиктов."""

    def setUp(self):
        self.user = User.objects.create_user(username='lab-verdict-user', password='pw')
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Lab Verdict', exchange_id='bybit',
        )

    def test_scheduler_once_calls_verdict_pass(self):
        from types import SimpleNamespace

        job = LabJob.objects.create(
            kind='scheduler_once', account=self.account, status='RUNNING',
            params_json='{}', created_by_id=self.user.id,
        )
        fake_session = SimpleNamespace(
            verify_cycle=lambda: True, release=lambda: None,
            event_sink=None, handle=None,
        )
        with patch(
            'apps.core.runtime_manager.RuntimeServiceManager.external_scheduler_active',
            return_value=False,
        ), patch(
            'apps.strategies.lab_jobs._open_scheduler_once_lease_session',
            return_value=fake_session,
        ), patch(
            'apps.market_data.tasks.run_market_data_scheduler', return_value=0,
        ), patch(
            'apps.market_data.management.commands.run_scheduler.run_verdicts',
        ) as verdicts:
            result = LabJobManager._execute_scheduler_once(job)
        verdicts.assert_called_once()
        self.assertTrue(result['ok'])
