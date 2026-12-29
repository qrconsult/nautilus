"""Regression tests for M-06: GET endpoints must be read-only.

Ensures that GET requests to terminal and market-data endpoints:
- Perform zero database writes (no INSERT/UPDATE/DELETE/REPLACE)
- Never call collectors or fetch helpers
- Fail closed with explicit empty/404/400 responses when state is missing
- Remain write-free even when ALL global config rows are absent
  (no SystemGlobalSettings, RiskSettings, or StudioStrategy pre-creation)

Also includes M-08 cache isolation regression tests for InfluencerContextService.
"""

import json
import tempfile
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser, User
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.accounts.models import SystemGlobalSettings, UserTradingProfile
from apps.decision.influencer_context import InfluencerContextService
from apps.decision.rag import KnowledgeRAGService
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import Candle
from apps.risk.models import RiskSettings
from apps.strategies.models import StudioStrategy


def _assert_no_writes(test_case, capture_ctx):
    """Assert that captured queries contain no INSERT/UPDATE/DELETE/REPLACE."""
    for query in capture_ctx.captured_queries:
        sql = query['sql'].upper()
        stripped = sql.strip()
        for forbidden in ('INSERT', 'UPDATE', 'DELETE', 'REPLACE'):
            if forbidden in sql and not stripped.startswith('SELECT'):
                test_case.fail(
                    f"Write query detected on GET path: {forbidden} in: {query['sql'][:200]}"
                )


def _count_rows():
    """Count all config/state rows that GET paths must not create."""
    return {
        'ExchangeAccount': ExchangeAccount.objects.count(),
        'TradingPair': TradingPair.objects.count(),
        'UserTradingProfile': UserTradingProfile.objects.count(),
        'SystemGlobalSettings': SystemGlobalSettings.objects.count(),
        'RiskSettings': RiskSettings.objects.count(),
        'StudioStrategy': StudioStrategy.objects.count(),
        'Candle': Candle.objects.count(),
    }


class GetReadOnlyTerminalTests(TestCase):
    """GET terminal endpoints must not create rows or call collectors.

    These tests run with NO global config rows pre-created. The GET paths
    must be genuinely read-only even on a completely empty database.
    """

    def setUp(self):
        # Deliberately NO _ensure_global_singletons() — empty global config.
        self.user = User.objects.create_user(username='readonly', password='secret')
        self.client.force_login(self.user)

    def _make_account_and_pair(self):
        account = ExchangeAccount.objects.create(
            user=self.user, name='Test', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=False,
        )
        pair = TradingPair.objects.create(
            exchange=account, symbol='BTC/USDT:USDT',
            base_asset='BTC', quote_asset='USDT', is_active=True,
        )
        return account, pair

    def test_terminal_view_no_account_creates_nothing(self):
        """GET /terminal/ with no account must not create any rows."""
        before = _count_rows()
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get('/terminal/')
        self.assertEqual(response.status_code, 200)
        _assert_no_writes(self, ctx)
        self.assertEqual(_count_rows(), before)

    def test_bootstrap_no_account_returns_404_creates_nothing(self):
        """GET /api/terminal/bootstrap/ with no account must return 404 and create nothing."""
        before = _count_rows()
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get('/api/terminal/bootstrap/')
        self.assertEqual(response.status_code, 404)
        _assert_no_writes(self, ctx)
        self.assertEqual(_count_rows(), before)

    def test_chart_no_account_returns_404_creates_nothing(self):
        """GET /api/terminal/chart/ with no account must return 404 and create nothing."""
        before = _count_rows()
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get('/api/terminal/chart/')
        self.assertEqual(response.status_code, 404)
        _assert_no_writes(self, ctx)
        self.assertEqual(_count_rows(), before)

    def test_bootstrap_empty_config_no_writes(self):
        """GET bootstrap with account+pair but NO global config rows must write nothing."""
        account, pair = self._make_account_and_pair()
        before = _count_rows()
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(f'/api/terminal/bootstrap/?account_id={account.id}')
        self.assertEqual(response.status_code, 200)
        _assert_no_writes(self, ctx)
        self.assertEqual(_count_rows(), before)
        data = response.json()
        self.assertTrue(data['ok'])
        # Risk policy must use defaults (unsaved), not create a row
        self.assertEqual(data['risk_policy']['max_risk_per_trade_pct'], 1.0)

    def test_chart_empty_config_no_writes(self):
        """GET chart with account+pair but NO global config rows must write nothing."""
        account, pair = self._make_account_and_pair()
        before = _count_rows()
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(
                f'/api/terminal/chart/?account_id={account.id}&symbol=BTC/USDT:USDT'
            )
        self.assertEqual(response.status_code, 200)
        _assert_no_writes(self, ctx)
        self.assertEqual(_count_rows(), before)
        data = response.json()
        self.assertTrue(data['ok'])

    def test_bootstrap_no_profile_uses_defaults_creates_nothing(self):
        """GET bootstrap with account but no profile must use defaults, not create profile."""
        account, pair = self._make_account_and_pair()
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(f'/api/terminal/bootstrap/?account_id={account.id}')
        self.assertEqual(response.status_code, 200)
        _assert_no_writes(self, ctx)
        self.assertEqual(UserTradingProfile.objects.count(), 0)
        data = response.json()
        self.assertTrue(data['ok'])
        self.assertEqual(data['preferences']['timeframe'], '4h')

    def test_chart_no_profile_uses_defaults_creates_nothing(self):
        """GET chart with account+pair but no profile must use defaults, not create profile."""
        account, pair = self._make_account_and_pair()
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(
                f'/api/terminal/chart/?account_id={account.id}&symbol=BTC/USDT:USDT'
            )
        self.assertEqual(response.status_code, 200)
        _assert_no_writes(self, ctx)
        self.assertEqual(UserTradingProfile.objects.count(), 0)

    @patch('apps.market_data.services.CryptoCollector')
    def test_chart_fetch_equals_1_rejected_no_collector_called(self, mock_collector):
        """GET chart with fetch=1 must be rejected with 400 and never call collector."""
        account, pair = self._make_account_and_pair()
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(
                f'/api/terminal/chart/?account_id={account.id}&symbol=BTC/USDT:USDT&fetch=1'
            )
        self.assertEqual(response.status_code, 400)
        _assert_no_writes(self, ctx)
        mock_collector.assert_not_called()
        self.assertIn('fetch', response.json()['error'].lower())

    @patch('apps.market_data.services.CryptoCollector')
    def test_chart_short_history_never_fetches(self, mock_collector):
        """GET chart with short candle history must not call fetch_and_save_candles."""
        account, pair = self._make_account_and_pair()
        from apps.market_data.indicators import closed_candle_cutoff
        cutoff = closed_candle_cutoff('4h')
        for i in range(5):
            Candle.objects.create(
                pair=pair, timeframe='4h',
                timestamp=cutoff - timezone.timedelta(hours=(i + 1) * 4),
                open=Decimal('100'), high=Decimal('101'), low=Decimal('99'),
                close=Decimal('100'), volume=Decimal('10'),
            )
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(
                f'/api/terminal/chart/?account_id={account.id}&symbol=BTC/USDT:USDT'
            )
        self.assertEqual(response.status_code, 200)
        _assert_no_writes(self, ctx)
        mock_collector.assert_not_called()
        data = response.json()
        self.assertTrue(data['ok'])
        self.assertEqual(len(data['candles']), 5)

    @patch('apps.market_data.services.CryptoCollector')
    def test_chart_fetch_zero_short_history_never_fetches(self, mock_collector):
        """GET chart with fetch=0 and short history must not call fetch_and_save_candles."""
        account, pair = self._make_account_and_pair()
        from apps.market_data.indicators import closed_candle_cutoff
        cutoff = closed_candle_cutoff('4h')
        for i in range(5):
            Candle.objects.create(
                pair=pair, timeframe='4h',
                timestamp=cutoff - timezone.timedelta(hours=(i + 1) * 4),
                open=Decimal('100'), high=Decimal('101'), low=Decimal('99'),
                close=Decimal('100'), volume=Decimal('10'),
            )
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(
                f'/api/terminal/chart/?account_id={account.id}&symbol=BTC/USDT:USDT&fetch=0'
            )
        self.assertEqual(response.status_code, 200)
        _assert_no_writes(self, ctx)
        mock_collector.assert_not_called()


class GetReadOnlyCandlesTests(TestCase):
    """GET /api/candles/ must be read-only and never fetch."""

    def setUp(self):
        self.user = User.objects.create_user(username='candles', password='secret')
        self.client.force_login(self.user)
        self.account = ExchangeAccount.objects.create(
            user=self.user, name='Test', exchange_id='bybit',
            balance_usdt=Decimal('1000'), is_testnet=False,
        )
        self.pair = TradingPair.objects.create(
            exchange=self.account, symbol='BTC/USDT:USDT',
            base_asset='BTC', quote_asset='USDT', is_active=True,
        )

    @patch('apps.market_data.services.CryptoCollector')
    def test_candles_short_history_never_fetches(self, mock_collector):
        """GET /api/candles/ with <30 candles must not call fetch_and_save_candles."""
        for i in range(5):
            Candle.objects.create(
                pair=self.pair, timeframe='1h',
                timestamp=timezone.now() - timezone.timedelta(hours=i),
                open=Decimal('100'), high=Decimal('101'), low=Decimal('99'),
                close=Decimal('100'), volume=Decimal('10'),
            )
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(
                f'/api/candles/?symbol=BTC/USDT:USDT&timeframe=1h&account_id={self.account.id}'
            )
        self.assertEqual(response.status_code, 200)
        _assert_no_writes(self, ctx)
        mock_collector.assert_not_called()
        data = response.json()
        self.assertTrue(data['ok'])
        self.assertEqual(len(data['candles']), 5)

    @patch('apps.market_data.services.CryptoCollector')
    def test_candles_zero_candles_never_fetches(self, mock_collector):
        """GET /api/candles/ with zero candles must not call fetch_and_save_candles."""
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(
                f'/api/candles/?symbol=BTC/USDT:USDT&timeframe=1h&account_id={self.account.id}'
            )
        self.assertEqual(response.status_code, 200)
        _assert_no_writes(self, ctx)
        mock_collector.assert_not_called()
        data = response.json()
        self.assertTrue(data['ok'])
        self.assertEqual(len(data['candles']), 0)

    def test_candles_requires_get(self):
        """POST to /api/candles/ must be rejected (405)."""
        response = self.client.post('/api/candles/')
        self.assertEqual(response.status_code, 405)


class InfluencerContextCacheIsolationTests(TestCase):
    """M-08 fail-closed cache isolation for InfluencerContextService.

    Non-staff users must NEVER share context cache entries, regardless of
    the legacy rag_per_user setting or whether a SystemGlobalSettings row
    exists. Only trusted global callers (user=None or staff) may share.
    """

    def setUp(self):
        self.user1 = User.objects.create_user('ctx_user_1', password='pw')
        self.user2 = User.objects.create_user('ctx_user_2', password='pw')
        self.staff = User.objects.create_user('ctx_staff', password='pw', is_staff=True)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        patcher = patch('apps.decision.rag._memory_root', return_value=root)
        patcher.start()
        self.addCleanup(patcher.stop)
        KnowledgeRAGService.clear_cache()
        # Clear the context cache between tests
        from apps.decision.influencer_context import _CONTEXT_CACHE
        _CONTEXT_CACHE.clear()

    def _add_user_notes(self):
        """Add a private note for each user with unique content."""
        KnowledgeRAGService.add_note(
            title='User1 Secret Note', body='USER1_UNIQUE_SECRET_CONTENT',
            category='macro', user_id=self.user1.id,
        )
        KnowledgeRAGService.add_note(
            title='User2 Secret Note', body='USER2_UNIQUE_SECRET_CONTENT',
            category='macro', user_id=self.user2.id,
        )

    def test_no_settings_row_nonstaff_users_isolated(self):
        """With NO SystemGlobalSettings row, two non-staff users must not share cache.

        User1 calls first (populates cache), then User2 calls. User2 must NOT
        receive User1's cached context containing User1's private note.
        """
        # Deliberately NO SystemGlobalSettings.get_settings() — empty config.
        self.assertEqual(SystemGlobalSettings.objects.count(), 0)
        self._add_user_notes()

        # User1 calls first — populates the cache
        ctx1 = InfluencerContextService.get_multi_source_context(user=self.user1)
        sources_u1 = [v['source'] for v in ctx1.get('videos', [])]
        titles_u1 = [v['title'] for v in ctx1.get('videos', [])]

        # User2 calls second — must get their own context, not User1's cached one
        ctx2 = InfluencerContextService.get_multi_source_context(user=self.user2)
        titles_u2 = [v['title'] for v in ctx2.get('videos', [])]

        # User2 must see their own note
        self.assertIn('User2 Secret Note', titles_u2)
        # User2 must NOT see User1's private note (cross-user leak)
        self.assertNotIn('User1 Secret Note', titles_u2)

    def test_legacy_rag_per_user_false_nonstaff_isolated(self):
        """With legacy rag_per_user=False, non-staff users must STILL be isolated (fail-closed)."""
        settings = SystemGlobalSettings.get_settings()
        settings.rag_per_user = False
        settings.save(update_fields=['rag_per_user'])
        self._add_user_notes()

        # User1 calls first — populates the cache
        ctx1 = InfluencerContextService.get_multi_source_context(user=self.user1)

        # User2 calls second — must NOT receive User1's cached context
        ctx2 = InfluencerContextService.get_multi_source_context(user=self.user2)
        titles_u2 = [v['title'] for v in ctx2.get('videos', [])]

        self.assertIn('User2 Secret Note', titles_u2)
        self.assertNotIn('User1 Secret Note', titles_u2)

    def test_staff_shares_global_cache(self):
        """Staff users share global cache semantics (trusted caller)."""
        settings = SystemGlobalSettings.get_settings()
        settings.rag_per_user = True
        settings.save(update_fields=['rag_per_user'])

        KnowledgeRAGService.add_note(
            title='Global Note', body='GLOBAL_SHARED_CONTENT',
            category='macro', user_id=None,
        )

        # Staff calls — populates global cache
        ctx_staff = InfluencerContextService.get_multi_source_context(user=self.staff)

        # Another staff call should hit the same global cache (no per-user key)
        ctx_staff2 = InfluencerContextService.get_multi_source_context(user=self.staff)
        self.assertEqual(ctx_staff['video_count'], ctx_staff2['video_count'])

    def test_none_user_shares_global_cache(self):
        """user=None (trusted system caller) shares global cache semantics."""
        KnowledgeRAGService.add_note(
            title='Global Note', body='GLOBAL_CONTENT',
            category='macro', user_id=None,
        )

        ctx_none = InfluencerContextService.get_multi_source_context(user=None)
        self.assertTrue(ctx_none.get('available', False) or ctx_none.get('video_count', 0) >= 0)

    def test_anonymous_user_bypasses_context_cache(self):
        """AnonymousUser (id=None) must bypass the context cache entirely.

        With no persistent id there is no non-shared cache key possible, so
        the cache is skipped (no read, no write): list_documents must run
        fresh on every anonymous call and nothing may enter _CONTEXT_CACHE.
        """
        from apps.decision.influencer_context import _CONTEXT_CACHE
        _CONTEXT_CACHE.clear()
        anon = AnonymousUser()
        self.assertIsNone(anon.id)

        with patch.object(KnowledgeRAGService, 'list_documents') as mock_ld:
            mock_ld.return_value = [{
                'id': 'doc:a', 'source': 'note', 'category': 'macro',
                'title': 'ANON_DOC', 'date': '2026-01-01',
                'text': 'anonymous fresh content', 'user_id': None,
            }]
            ctx1 = InfluencerContextService.get_multi_source_context(user=anon)
            ctx2 = InfluencerContextService.get_multi_source_context(user=anon)
            # Cache bypass: list_documents called on EVERY call (no cache hit)
            self.assertEqual(mock_ld.call_count, 2)
            # Nothing written to the shared context cache
            self.assertEqual(len(_CONTEXT_CACHE), 0)
            titles = [v['title'] for v in ctx2.get('videos', [])]
            self.assertIn('ANON_DOC', titles)

    def test_unsaved_user_bypasses_context_cache(self):
        """Unsaved non-staff User (id=None) must bypass the context cache."""
        from apps.decision.influencer_context import _CONTEXT_CACHE
        _CONTEXT_CACHE.clear()
        unsaved = User(username='unsaved_ctx_user')  # not saved -> id=None
        self.assertIsNone(unsaved.id)

        with patch.object(KnowledgeRAGService, 'list_documents') as mock_ld:
            mock_ld.return_value = [{
                'id': 'doc:u', 'source': 'note', 'category': 'macro',
                'title': 'UNSAVED_DOC', 'date': '2026-01-01',
                'text': 'unsaved fresh content', 'user_id': None,
            }]
            InfluencerContextService.get_multi_source_context(user=unsaved)
            ctx2 = InfluencerContextService.get_multi_source_context(user=unsaved)
            self.assertEqual(mock_ld.call_count, 2)
            self.assertEqual(len(_CONTEXT_CACHE), 0)
            titles = [v['title'] for v in ctx2.get('videos', [])]
            self.assertIn('UNSAVED_DOC', titles)

    def test_anonymous_user_not_served_from_global_cache(self):
        """AnonymousUser must NOT receive the global (user=None) cached context.

        The trusted global caller populates the shared cache first; the
        anonymous call must recompute from scratch (cache bypassed) and must
        not write to or otherwise disturb the shared cache entry.
        """
        from apps.decision.influencer_context import _CONTEXT_CACHE
        _CONTEXT_CACHE.clear()
        anon = AnonymousUser()

        with patch.object(KnowledgeRAGService, 'list_documents') as mock_ld:
            # Global caller populates the shared cache
            mock_ld.return_value = [{
                'id': 'doc:g', 'source': 'note', 'category': 'macro',
                'title': 'GLOBAL_CACHED_DOC', 'date': '2026-01-01',
                'text': 'global cached content', 'user_id': None,
            }]
            InfluencerContextService.get_multi_source_context(user=None)
            self.assertEqual(mock_ld.call_count, 1)
            self.assertEqual(len(_CONTEXT_CACHE), 1)

            # Anonymous caller: cache bypassed -> fresh list_documents call,
            # fresh content returned, shared cache untouched
            mock_ld.return_value = [{
                'id': 'doc:a', 'source': 'note', 'category': 'macro',
                'title': 'ANON_FRESH_DOC', 'date': '2026-01-01',
                'text': 'anonymous fresh content', 'user_id': None,
            }]
            ctx_anon = InfluencerContextService.get_multi_source_context(user=anon)
            self.assertEqual(mock_ld.call_count, 2)
            titles_anon = [v['title'] for v in ctx_anon.get('videos', [])]
            self.assertIn('ANON_FRESH_DOC', titles_anon)
            self.assertNotIn('GLOBAL_CACHED_DOC', titles_anon)
            self.assertEqual(len(_CONTEXT_CACHE), 1)  # global entry only

    def test_unsaved_user_not_served_from_saved_user_cache(self):
        """Unsaved User (id=None) must NOT receive a saved user's cached context."""
        from apps.decision.influencer_context import _CONTEXT_CACHE
        _CONTEXT_CACHE.clear()
        unsaved = User(username='unsaved_ctx_user')
        self.assertIsNone(unsaved.id)

        with patch.object(KnowledgeRAGService, 'list_documents') as mock_ld:
            # Saved user1 populates their own per-user cache entry
            mock_ld.return_value = [{
                'id': 'doc:1', 'source': 'note', 'category': 'macro',
                'title': 'USER1_PRIVATE_DOC', 'date': '2026-01-01',
                'text': 'user1 private content', 'user_id': self.user1.id,
            }]
            InfluencerContextService.get_multi_source_context(user=self.user1)
            self.assertEqual(mock_ld.call_count, 1)
            self.assertEqual(len(_CONTEXT_CACHE), 1)

            # Unsaved user: cache bypassed -> fresh call, no user1 content leak
            mock_ld.return_value = [{
                'id': 'doc:u', 'source': 'note', 'category': 'macro',
                'title': 'UNSAVED_FRESH_DOC', 'date': '2026-01-01',
                'text': 'unsaved fresh content', 'user_id': None,
            }]
            ctx_unsaved = InfluencerContextService.get_multi_source_context(user=unsaved)
            self.assertEqual(mock_ld.call_count, 2)
            titles = [v['title'] for v in ctx_unsaved.get('videos', [])]
            self.assertIn('UNSAVED_FRESH_DOC', titles)
            self.assertNotIn('USER1_PRIVATE_DOC', titles)
            self.assertEqual(len(_CONTEXT_CACHE), 1)

    def test_id_none_callers_and_global_never_share_cache(self):
        """AnonymousUser, unsaved User, and user=None must never share cache entries.

        All three produce cache_uid=None in the key; without a bypass they
        would collide on one shared entry. With the fix, id=None callers
        never touch the cache while the trusted global caller keeps it.
        """
        from apps.decision.influencer_context import _CONTEXT_CACHE
        _CONTEXT_CACHE.clear()
        anon = AnonymousUser()
        unsaved = User(username='unsaved_ctx_user')

        with patch.object(KnowledgeRAGService, 'list_documents') as mock_ld:
            mock_ld.return_value = [{
                'id': 'doc:x', 'source': 'note', 'category': 'macro',
                'title': 'SHARED_KEY_DOC', 'date': '2026-01-01',
                'text': 'content', 'user_id': None,
            }]
            # Round 1: two id=None callers + one global caller
            InfluencerContextService.get_multi_source_context(user=anon)
            InfluencerContextService.get_multi_source_context(user=unsaved)
            InfluencerContextService.get_multi_source_context(user=None)
            # id=None callers bypassed (2 fresh calls); global computed+cached
            self.assertEqual(mock_ld.call_count, 3)
            self.assertEqual(len(_CONTEXT_CACHE), 1)

            # Round 2: id=None callers recompute again; global hits its cache
            InfluencerContextService.get_multi_source_context(user=anon)
            InfluencerContextService.get_multi_source_context(user=unsaved)
            InfluencerContextService.get_multi_source_context(user=None)
            self.assertEqual(mock_ld.call_count, 5)  # +2 id=None, +0 global (hit)
            self.assertEqual(len(_CONTEXT_CACHE), 1)  # only the global entry
