"""Security tests for M-03 (knowledge-job IDOR) and M-04 (advisor-request IDOR)."""

import json
import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from apps.decision import advisor as advisor_module
from apps.decision.advisor import (
    _advisor_requests,
    _advisor_requests_lock,
    cancel_advisor_request,
    get_advisor_status,
    start_advisor_request,
)
from apps.decision.models import KnowledgeSyncJob
from apps.decision.pipeline import KnowledgeJobManager
from apps.exchanges.models import ExchangeAccount, TradingPair


class KnowledgeJobIdORTests(TestCase):
    """M-03: api_knowledge_jobs must not mutate DB on GET and must scope jobs by owner."""

    def setUp(self):
        self.user_a = User.objects.create_user('user_a', password='pw')
        self.user_b = User.objects.create_user('user_b', password='pw')
        self.staff = User.objects.create_user('staff', password='pw', is_staff=True)
        # Job owned by user A
        self.job_a = KnowledgeSyncJob.objects.create(
            kind='rss', status='RUNNING', stage='fetching',
            created_by_id=self.user_a.id,
        )
        # Job owned by user B
        self.job_b = KnowledgeSyncJob.objects.create(
            kind='youtube', status='QUEUED', stage='queued',
            created_by_id=self.user_b.id,
        )
        # NULL-owner job (legacy)
        self.job_null = KnowledgeSyncJob.objects.create(
            kind='all', status='DONE', stage='done',
            created_by_id=None,
        )

    def test_nonstaff_list_shows_only_own_jobs(self):
        self.client.force_login(self.user_a)
        resp = self.client.get('/api/knowledge/jobs/')
        self.assertEqual(resp.status_code, 200)
        jobs = resp.json()['jobs']
        job_ids = {j['id'] for j in jobs}
        self.assertIn(str(self.job_a.id), job_ids)
        self.assertNotIn(str(self.job_b.id), job_ids)
        self.assertNotIn(str(self.job_null.id), job_ids)

    def test_nonstaff_detail_other_user_returns_404(self):
        self.client.force_login(self.user_a)
        resp = self.client.get(f'/api/knowledge/jobs/?job_id={self.job_b.id}')
        self.assertEqual(resp.status_code, 404)

    def test_nonstaff_detail_null_owner_returns_404(self):
        self.client.force_login(self.user_a)
        resp = self.client.get(f'/api/knowledge/jobs/?job_id={self.job_null.id}')
        self.assertEqual(resp.status_code, 404)

    def test_staff_sees_global_jobs(self):
        self.client.force_login(self.staff)
        resp = self.client.get('/api/knowledge/jobs/')
        self.assertEqual(resp.status_code, 200)
        jobs = resp.json()['jobs']
        job_ids = {j['id'] for j in jobs}
        self.assertIn(str(self.job_a.id), job_ids)
        self.assertIn(str(self.job_b.id), job_ids)
        self.assertIn(str(self.job_null.id), job_ids)

    def test_staff_detail_any_job(self):
        self.client.force_login(self.staff)
        resp = self.client.get(f'/api/knowledge/jobs/?job_id={self.job_b.id}')
        self.assertEqual(resp.status_code, 200)

    def test_get_does_not_call_reap_stale(self):
        # Create a stale RUNNING job (updated >30 min ago)
        stale_job = KnowledgeSyncJob.objects.create(
            kind='rss', status='RUNNING', stage='fetching',
            created_by_id=self.user_a.id,
        )
        old_time = timezone.now() - timedelta(minutes=60)
        KnowledgeSyncJob.objects.filter(id=stale_job.id).update(updated_at=old_time)

        self.client.force_login(self.user_a)
        with patch.object(KnowledgeJobManager, 'reap_stale') as mock_reap:
            resp = self.client.get('/api/knowledge/jobs/')
            self.assertEqual(resp.status_code, 200)
            mock_reap.assert_not_called()

        # Job should still be RUNNING (not reaped)
        stale_job.refresh_from_db()
        self.assertEqual(stale_job.status, 'RUNNING')

    def test_enqueue_user_a_does_not_reap_user_b_active_job(self):
        # User B has an active RUNNING job with kind='youtube'
        active_b = KnowledgeSyncJob.objects.create(
            kind='youtube', status='RUNNING', stage='fetching',
            created_by_id=self.user_b.id,
        )
        # User A enqueues 'youtube' — should NOT reuse or reap B's job
        # (user A has no active 'youtube' job)
        with patch.object(KnowledgeJobManager, '_execute_job'):
            job, reused = KnowledgeJobManager.enqueue_or_reuse(
                kind='youtube', user_id=self.user_a.id, sync=True,
            )
        self.assertFalse(reused)
        self.assertNotEqual(str(job.id), str(active_b.id))
        # B's job should still be RUNNING (not reaped)
        active_b.refresh_from_db()
        self.assertEqual(active_b.status, 'RUNNING')

    def test_enqueue_user_a_reuses_own_active_job(self):
        # User A has an active RUNNING job
        active_a = KnowledgeSyncJob.objects.create(
            kind='rss', status='RUNNING', stage='fetching',
            created_by_id=self.user_a.id,
        )
        with patch.object(KnowledgeJobManager, '_execute_job'):
            job, reused = KnowledgeJobManager.enqueue_or_reuse(
                kind='rss', user_id=self.user_a.id, sync=True,
            )
        self.assertTrue(reused)
        self.assertEqual(str(job.id), str(active_a.id))


class AdvisorRequestIdORTests(TestCase):
    """M-04: advisor request registry must enforce ownership."""

    def setUp(self):
        with _advisor_requests_lock:
            _advisor_requests.clear()
        self.user_a = User.objects.create_user('adv_user_a', password='pw')
        self.user_b = User.objects.create_user('adv_user_b', password='pw')

    def tearDown(self):
        with _advisor_requests_lock:
            _advisor_requests.clear()

    def test_owner_can_status_own_request(self):
        rid = str(uuid.uuid4())
        start_advisor_request(rid, owner_id=self.user_a.id)
        status = get_advisor_status(rid, owner_id=self.user_a.id)
        self.assertNotEqual(status['stage'], 'unknown')
        # owner_id is internal, not exposed in the response
        self.assertNotIn('owner_id', status)

    def test_owner_b_denied_status_without_data(self):
        rid = str(uuid.uuid4())
        start_advisor_request(rid, owner_id=self.user_a.id)
        status = get_advisor_status(rid, owner_id=self.user_b.id)
        self.assertEqual(status['stage'], 'unknown')
        self.assertNotIn('owner_id', status)

    def test_owner_b_denied_cancel_without_mutation(self):
        rid = str(uuid.uuid4())
        start_advisor_request(rid, owner_id=self.user_a.id)
        result = cancel_advisor_request(rid, owner_id=self.user_b.id)
        self.assertFalse(result)
        # Original owner's request should NOT be cancelled
        status = get_advisor_status(rid, owner_id=self.user_a.id)
        self.assertFalse(status.get('cancelled', False))

    def test_owner_can_cancel_own_request(self):
        rid = str(uuid.uuid4())
        start_advisor_request(rid, owner_id=self.user_a.id)
        result = cancel_advisor_request(rid, owner_id=self.user_a.id)
        self.assertTrue(result)
        status = get_advisor_status(rid, owner_id=self.user_a.id)
        self.assertTrue(status.get('cancelled', False))

    def test_legacy_owner_none_accessible_to_trusted_caller(self):
        # Simulate a legacy record without owner_id
        rid = str(uuid.uuid4())
        with _advisor_requests_lock:
            _advisor_requests[rid] = {
                'stage': 'context', 'done': False, 'cancelled': False,
            }
        # Trusted caller (owner_id=None) can access
        status = get_advisor_status(rid, owner_id=None)
        self.assertNotEqual(status['stage'], 'unknown')
        # Non-trusted caller (owner_id set) is denied
        status = get_advisor_status(rid, owner_id=self.user_a.id)
        self.assertEqual(status['stage'], 'unknown')

    def test_start_rejects_conflicting_owner(self):
        rid = str(uuid.uuid4())
        result = start_advisor_request(rid, owner_id=self.user_a.id)
        self.assertTrue(result)
        # User B tries to start with same request_id
        result = start_advisor_request(rid, owner_id=self.user_b.id)
        self.assertFalse(result)

    def test_trusted_caller_global_access(self):
        rid = str(uuid.uuid4())
        start_advisor_request(rid, owner_id=self.user_a.id)
        # Trusted caller (owner_id=None) can access any request
        status = get_advisor_status(rid, owner_id=None)
        self.assertNotEqual(status['stage'], 'unknown')
        result = cancel_advisor_request(rid, owner_id=None)
        self.assertTrue(result)


class WebAdvisorIdORTests(TestCase):
    """M-04: web advisor API must generate UUID and enforce ownership."""

    def setUp(self):
        with _advisor_requests_lock:
            _advisor_requests.clear()
        self.user_a = User.objects.create_user('web_a', password='pw')
        self.user_b = User.objects.create_user('web_b', password='pw')
        self.account_a = ExchangeAccount.objects.create(
            user=self.user_a, name='Bybit', exchange_id='bybit',
            balance_usdt=Decimal('1000'),
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account_a, symbol='BTC/USDT:USDT',
            base_asset='BTC', quote_asset='USDT',
        )

    def tearDown(self):
        with _advisor_requests_lock:
            _advisor_requests.clear()

    def _post_json(self, url, data):
        return self.client.post(
            url, data=json.dumps(data), content_type='application/json',
        )

    def test_ask_without_request_id_returns_generated_uuid(self):
        self.client.force_login(self.user_a)
        with patch('apps.decision.advisor.NautilusAdvisorService._ask_impl') as mock_impl:
            mock_impl.return_value = {'answer': 'test', 'verdict': 'HOLD'}
            resp = self._post_json('/api/advisor/ask/', {
                'question': 'test question',
                'account_id': self.account_a.id,
            })
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertTrue(payload['ok'])
        self.assertIn('request_id', payload)
        # Should be a valid UUID
        uuid.UUID(payload['request_id'])

    def test_user_b_cannot_status_user_a_request(self):
        # User A starts a request
        rid = str(uuid.uuid4())
        start_advisor_request(rid, owner_id=self.user_a.id)
        # User B tries to get status
        self.client.force_login(self.user_b)
        resp = self._post_json('/api/advisor/ask/', {
            'action': 'status',
            'request_id': rid,
        })
        self.assertEqual(resp.status_code, 200)
        status = resp.json()['status']
        self.assertEqual(status['stage'], 'unknown')

    def test_user_b_cannot_cancel_user_a_request(self):
        rid = str(uuid.uuid4())
        start_advisor_request(rid, owner_id=self.user_a.id)
        self.client.force_login(self.user_b)
        resp = self._post_json('/api/advisor/ask/', {
            'action': 'cancel',
            'request_id': rid,
        })
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.json()['cancelled'])
        # Original request should NOT be cancelled
        status = get_advisor_status(rid, owner_id=self.user_a.id)
        self.assertFalse(status.get('cancelled', False))

    def test_user_b_cannot_reuse_user_a_request_id_for_ask(self):
        rid = str(uuid.uuid4())
        start_advisor_request(rid, owner_id=self.user_a.id)
        self.client.force_login(self.user_b)
        with patch('apps.decision.advisor.NautilusAdvisorService._ask_impl') as mock_impl:
            resp = self._post_json('/api/advisor/ask/', {
                'question': 'hijack attempt',
                'account_id': self.account_a.id,
                'request_id': rid,
            })
        self.assertEqual(resp.status_code, 403)
        mock_impl.assert_not_called()

    def test_staff_can_reuse_user_a_request_id_for_ask(self):
        """Staff (owner_id=None, trusted global) can reuse any existing request_id for ask."""
        rid = str(uuid.uuid4())
        start_advisor_request(rid, owner_id=self.user_a.id)
        staff_user = User.objects.create_user('staff_user', password='pw', is_staff=True)
        account_staff = ExchangeAccount.objects.create(
            user=staff_user, name='Bybit', exchange_id='bybit',
            balance_usdt=Decimal('1000'),
        )
        self.client.force_login(staff_user)
        with patch('apps.decision.advisor.NautilusAdvisorService._ask_impl') as mock_impl:
            mock_impl.return_value = {'answer': 'test', 'verdict': 'HOLD'}
            resp = self._post_json('/api/advisor/ask/', {
                'question': 'staff override',
                'account_id': account_staff.id,
                'request_id': rid,
            })
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()['ok'])
        mock_impl.assert_called_once()

    def test_own_status_works_after_ask(self):
        self.client.force_login(self.user_a)
        with patch('apps.decision.advisor.NautilusAdvisorService._ask_impl') as mock_impl:
            mock_impl.return_value = {'answer': 'test', 'verdict': 'HOLD'}
            resp = self._post_json('/api/advisor/ask/', {
                'question': 'test question',
                'account_id': self.account_a.id,
            })
        self.assertEqual(resp.status_code, 200)
        rid = resp.json()['request_id']
        # Now check status with the same user
        resp = self._post_json('/api/advisor/ask/', {
            'action': 'status',
            'request_id': rid,
        })
        self.assertEqual(resp.status_code, 200)
        status = resp.json()['status']
        self.assertNotEqual(status['stage'], 'unknown')
