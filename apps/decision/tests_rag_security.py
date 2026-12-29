"""Security tests for RAG per-user isolation and global-note deletion (M-08)."""
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase

from apps.accounts.models import SystemGlobalSettings
from apps.decision.models import KnowledgeChunk
from apps.decision.rag import KnowledgeRAGService
from apps.decision.vector_store import (
    EmbeddingProvider,
    SQLiteVectorStore,
    index_rag_documents,
)


class DeterministicMockEmbeddingProvider(EmbeddingProvider):
    """Simple deterministic embedding provider for offline tests."""

    model_name = 'mock-security-v1'

    def embed(self, texts: list[str], input_type: str | None = None) -> list[list[float]] | None:
        vectors = []
        for text in texts:
            lower = (text or '').lower()
            vec = [0.0] * 4
            if 'bitcoin' in lower or 'btc' in lower or 'биткоин' in lower:
                vec[0] = 1.0
            if 'rate' in lower or 'fed' in lower or 'ставка' in lower:
                vec[1] = 1.0
            if 'war' in lower or 'sanctions' in lower:
                vec[2] = 1.0
            if all(v == 0.0 for v in vec):
                vec[3] = 0.01
            vectors.append(vec)
        return vectors


class RagSecurityIsolationTests(TestCase):
    """Test fail-closed per-user isolation regardless of legacy rag_per_user flag."""

    def setUp(self):
        self.user1 = User.objects.create_user('sec_user_1', password='pw')
        self.user2 = User.objects.create_user('sec_user_2', password='pw')
        self.staff = User.objects.create_user('sec_staff', password='pw', is_staff=True)
        self.settings = SystemGlobalSettings.get_settings()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        patcher = patch('apps.decision.rag._memory_root', return_value=root)
        patcher.start()
        self.addCleanup(patcher.stop)
        KnowledgeRAGService.clear_cache()

    def _set_legacy_flag(self, value: bool):
        self.settings.rag_per_user = value
        self.settings.save(update_fields=['rag_per_user'])

    def test_legacy_false_nonstaff_cannot_list_other_users_private_note(self):
        """With rag_per_user=False (legacy row), non-staff user1 still cannot list user2's private note."""
        self._set_legacy_flag(False)
        KnowledgeRAGService.add_note(
            title='User2 Private Note', body='SECRET_USER2_CONTENT',
            category='macro', user_id=self.user2.id,
        )
        KnowledgeRAGService.add_note(
            title='User1 Private Note', body='SECRET_USER1_CONTENT',
            category='macro', user_id=self.user1.id,
        )
        KnowledgeRAGService.add_note(
            title='Shared Global Note', body='SHARED_CONTENT',
            category='macro', user_id=None,
        )

        docs_user1 = KnowledgeRAGService.list_documents(user=self.user1)
        titles_u1 = [d['title'] for d in docs_user1]
        self.assertIn('User1 Private Note', titles_u1)
        self.assertIn('Shared Global Note', titles_u1)
        self.assertNotIn('User2 Private Note', titles_u1)

    def test_legacy_false_nonstaff_cannot_search_other_users_private_note(self):
        """With rag_per_user=False, non-staff user1 search excludes user2's private note."""
        self._set_legacy_flag(False)
        KnowledgeRAGService.add_note(
            title='User2 Searchable', body='UNIQUESEARCHTERM_USER2',
            category='macro', user_id=self.user2.id,
        )
        KnowledgeRAGService.add_note(
            title='User1 Searchable', body='UNIQUESEARCHTERM_USER1',
            category='macro', user_id=self.user1.id,
        )

        res_u1 = KnowledgeRAGService.search('UNIQUESEARCHTERM_USER2', user=self.user1)
        titles = [r['title'] for r in res_u1['results']]
        self.assertNotIn('User2 Searchable', titles)

        res_u1_own = KnowledgeRAGService.search('UNIQUESEARCHTERM_USER1', user=self.user1)
        titles_own = [r['title'] for r in res_u1_own['results']]
        self.assertIn('User1 Searchable', titles_own)

    def test_legacy_false_staff_sees_all_private_notes(self):
        """Staff can see all private notes even with legacy rag_per_user=False."""
        self._set_legacy_flag(False)
        KnowledgeRAGService.add_note(
            title='User1 Private', body='PRIVATE_U1', category='macro', user_id=self.user1.id,
        )
        KnowledgeRAGService.add_note(
            title='User2 Private', body='PRIVATE_U2', category='macro', user_id=self.user2.id,
        )

        docs_staff = KnowledgeRAGService.list_documents(user=self.staff)
        titles = [d['title'] for d in docs_staff]
        self.assertIn('User1 Private', titles)
        self.assertIn('User2 Private', titles)

    def test_should_isolate_for_user_fail_closed(self):
        """_should_isolate_for_user returns True for non-staff regardless of legacy flag."""
        self._set_legacy_flag(False)
        self.assertTrue(KnowledgeRAGService._should_isolate_for_user(self.user1))
        self.assertTrue(KnowledgeRAGService._should_isolate_for_user(self.user2))
        self.assertFalse(KnowledgeRAGService._should_isolate_for_user(self.staff))
        self.assertFalse(KnowledgeRAGService._should_isolate_for_user(None))

        self._set_legacy_flag(True)
        self.assertTrue(KnowledgeRAGService._should_isolate_for_user(self.user1))
        self.assertFalse(KnowledgeRAGService._should_isolate_for_user(self.staff))
        self.assertFalse(KnowledgeRAGService._should_isolate_for_user(None))


class RagSecurityVectorIsolationTests(TestCase):
    """Test vector-search isolation and index pruning fail-closed behavior."""

    def setUp(self):
        self.user1 = User.objects.create_user('vec_user_1', password='pw')
        self.user2 = User.objects.create_user('vec_user_2', password='pw')
        self.staff = User.objects.create_user('vec_staff', password='pw', is_staff=True)
        self.settings = SystemGlobalSettings.get_settings()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        patcher = patch('apps.decision.rag._memory_root', return_value=root)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.provider = DeterministicMockEmbeddingProvider()
        self.store = SQLiteVectorStore()
        KnowledgeRAGService.clear_cache()

    def _set_legacy_flag(self, value: bool):
        self.settings.rag_per_user = value
        self.settings.save(update_fields=['rag_per_user'])

    def test_vector_search_isolate_flag_true_for_nonstaff_legacy_false(self):
        """Vector-search isolate is True for non-staff even with legacy rag_per_user=False."""
        self._set_legacy_flag(False)
        self.assertTrue(KnowledgeRAGService._should_isolate_for_user(self.user1))
        self.assertFalse(KnowledgeRAGService._should_isolate_for_user(self.staff))
        self.assertFalse(KnowledgeRAGService._should_isolate_for_user(None))

    def test_vector_search_excludes_other_users_chunks_legacy_false(self):
        """Vector search for non-staff excludes other users' chunks even with legacy False."""
        self._set_legacy_flag(False)
        KnowledgeRAGService.add_note(
            title='User2 Bitcoin Note', body='bitcoin secret user2 content',
            category='macro', user_id=self.user2.id,
        )
        KnowledgeRAGService.add_note(
            title='User1 Bitcoin Note', body='bitcoin own user1 content',
            category='macro', user_id=self.user1.id,
        )
        index_rag_documents(user=self.user2, provider=self.provider, store=self.store)

        # User1 searches for bitcoin — should not find user2's note
        q_vec = self.provider.embed(['bitcoin'])[0]
        hits = self.store.search_similar(
            query_vec=q_vec, limit=10,
            user_id=self.user1.id, isolate_user=True,
        )
        titles = [h['title'] for h in hits]
        self.assertNotIn('User2 Bitcoin Note', titles)

    def test_index_pruning_does_not_delete_other_users_chunks(self):
        """Index pruning for non-staff does not delete another user's chunks."""
        self._set_legacy_flag(False)
        # Create notes for both users
        note_u2 = KnowledgeRAGService.add_note(
            title='User2 Note', body='user2 content', category='macro', user_id=self.user2.id,
        )
        note_u1 = KnowledgeRAGService.add_note(
            title='User1 Note', body='user1 content', category='macro', user_id=self.user1.id,
        )
        # Index as user2 (so user2's chunks exist in the vector store)
        index_rag_documents(user=self.user2, provider=self.provider, store=self.store)

        # Verify user2's chunks exist
        u2_chunks = KnowledgeChunk.objects.filter(user_id=self.user2.id)
        self.assertGreater(u2_chunks.count(), 0)

        # Now index as user1 — user2's note is NOT visible to user1 (isolation),
        # but pruning should NOT delete user2's chunks because they're filtered out
        # of the prunable queryset.
        index_rag_documents(user=self.user1, provider=self.provider, store=self.store)

        # user2's chunks should still exist (not pruned by user1's indexing)
        u2_chunks_after = KnowledgeChunk.objects.filter(user_id=self.user2.id)
        self.assertGreater(u2_chunks_after.count(), 0)

    def test_index_pruning_staff_can_prune_global(self):
        """Staff indexing can prune global (user_id=None) chunks."""
        self._set_legacy_flag(False)
        note_global = KnowledgeRAGService.add_note(
            title='Global Note', body='global content', category='macro', user_id=None,
        )
        index_rag_documents(user=self.staff, provider=self.provider, store=self.store)

        global_chunks = KnowledgeChunk.objects.filter(user_id__isnull=True)
        self.assertGreater(global_chunks.count(), 0)

        # Delete the global note
        KnowledgeRAGService.delete_note(note_global['id'], user=self.staff)

        # Re-index as staff — should prune the global chunks
        index_rag_documents(user=self.staff, provider=self.provider, store=self.store)

        global_chunks_after = KnowledgeChunk.objects.filter(user_id__isnull=True)
        # The global note's chunks should be pruned (or at least the note: prefixed ones)
        note_chunks = KnowledgeChunk.objects.filter(doc_id__startswith='note:')
        # After deletion and reindex, the deleted note's chunks should be gone
        deleted_doc_id = f"note:{note_global['id']}"
        self.assertEqual(KnowledgeChunk.objects.filter(doc_id=deleted_doc_id).count(), 0)


class RagSecurityDeletionTests(TestCase):
    """Test delete_note ownership enforcement."""

    def setUp(self):
        self.user1 = User.objects.create_user('del_user_1', password='pw')
        self.user2 = User.objects.create_user('del_user_2', password='pw')
        self.staff = User.objects.create_user('del_staff', password='pw', is_staff=True)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        patcher = patch('apps.decision.rag._memory_root', return_value=root)
        patcher.start()
        self.addCleanup(patcher.stop)
        KnowledgeRAGService.clear_cache()

    def test_nonstaff_can_delete_own_note(self):
        """Non-staff can delete their own note."""
        note = KnowledgeRAGService.add_note(
            title='My Note', body='my content', category='macro', user_id=self.user1.id,
        )
        result = KnowledgeRAGService.delete_note(note['id'], user=self.user1)
        self.assertTrue(result)

    def test_nonstaff_cannot_delete_other_users_note(self):
        """Non-staff cannot delete another user's note."""
        note = KnowledgeRAGService.add_note(
            title='User2 Note', body='user2 content', category='macro', user_id=self.user2.id,
        )
        result = KnowledgeRAGService.delete_note(note['id'], user=self.user1)
        self.assertFalse(result)
        # Verify note still exists
        notes = KnowledgeRAGService._load_notes()
        self.assertTrue(any(n['id'] == note['id'] for n in notes))

    def test_nonstaff_cannot_delete_global_note(self):
        """Non-staff cannot delete a global note (user_id=None)."""
        note = KnowledgeRAGService.add_note(
            title='Global Note', body='global content', category='macro', user_id=None,
        )
        result = KnowledgeRAGService.delete_note(note['id'], user=self.user1)
        self.assertFalse(result)
        # Verify note still exists
        notes = KnowledgeRAGService._load_notes()
        self.assertTrue(any(n['id'] == note['id'] for n in notes))

    def test_staff_can_delete_global_note(self):
        """Staff can delete a global note (user_id=None)."""
        note = KnowledgeRAGService.add_note(
            title='Global Note', body='global content', category='macro', user_id=None,
        )
        result = KnowledgeRAGService.delete_note(note['id'], user=self.staff)
        self.assertTrue(result)

    def test_staff_can_delete_other_users_note(self):
        """Staff can delete another user's note."""
        note = KnowledgeRAGService.add_note(
            title='User2 Note', body='user2 content', category='macro', user_id=self.user2.id,
        )
        result = KnowledgeRAGService.delete_note(note['id'], user=self.staff)
        self.assertTrue(result)

    def test_trusted_none_caller_can_delete_any_note(self):
        """Trusted user=None caller retains existing behavior (can delete any note)."""
        note = KnowledgeRAGService.add_note(
            title='User2 Note', body='user2 content', category='macro', user_id=self.user2.id,
        )
        result = KnowledgeRAGService.delete_note(note['id'], user=None)
        self.assertTrue(result)


class RagSecurityAnonymousUserTests(TestCase):
    """Regression tests for AnonymousUser / unsaved user (id=None) fail-closed behavior."""

    def setUp(self):
        from django.contrib.auth.models import AnonymousUser

        self.user1 = User.objects.create_user('anon_user_1', password='pw')
        self.user2 = User.objects.create_user('anon_user_2', password='pw')
        self.staff = User.objects.create_user('anon_staff', password='pw', is_staff=True)
        self.anonymous = AnonymousUser()
        self.unsaved = User(username='unsaved_user')  # id=None, not saved
        self.settings = SystemGlobalSettings.get_settings()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        patcher = patch('apps.decision.rag._memory_root', return_value=root)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.provider = DeterministicMockEmbeddingProvider()
        self.store = SQLiteVectorStore()
        KnowledgeRAGService.clear_cache()

    def _set_legacy_flag(self, value: bool):
        self.settings.rag_per_user = value
        self.settings.save(update_fields=['rag_per_user'])

    def test_should_isolate_returns_true_for_anonymous_user(self):
        """_should_isolate_for_user returns True for AnonymousUser (id=None)."""
        self.assertIsNone(self.anonymous.id)
        self.assertTrue(KnowledgeRAGService._should_isolate_for_user(self.anonymous))

    def test_should_isolate_returns_true_for_unsaved_user(self):
        """_should_isolate_for_user returns True for unsaved User (id=None)."""
        self.assertIsNone(self.unsaved.id)
        self.assertTrue(KnowledgeRAGService._should_isolate_for_user(self.unsaved))

    def test_anonymous_cannot_list_private_notes(self):
        """AnonymousUser cannot list any user's private notes, only global ones."""
        self._set_legacy_flag(False)
        KnowledgeRAGService.add_note(
            title='User1 Private', body='PRIVATE_U1', category='macro', user_id=self.user1.id,
        )
        KnowledgeRAGService.add_note(
            title='User2 Private', body='PRIVATE_U2', category='macro', user_id=self.user2.id,
        )
        KnowledgeRAGService.add_note(
            title='Global Note', body='GLOBAL', category='macro', user_id=None,
        )

        docs = KnowledgeRAGService.list_documents(user=self.anonymous)
        titles = [d['title'] for d in docs]
        self.assertNotIn('User1 Private', titles)
        self.assertNotIn('User2 Private', titles)
        self.assertIn('Global Note', titles)

    def test_unsaved_cannot_list_private_notes(self):
        """Unsaved User (id=None) cannot list any user's private notes."""
        self._set_legacy_flag(False)
        KnowledgeRAGService.add_note(
            title='User1 Private', body='PRIVATE_U1', category='macro', user_id=self.user1.id,
        )
        KnowledgeRAGService.add_note(
            title='Global Note', body='GLOBAL', category='macro', user_id=None,
        )

        docs = KnowledgeRAGService.list_documents(user=self.unsaved)
        titles = [d['title'] for d in docs]
        self.assertNotIn('User1 Private', titles)
        self.assertIn('Global Note', titles)

    def test_anonymous_cannot_search_private_notes(self):
        """AnonymousUser search excludes all users' private notes."""
        self._set_legacy_flag(False)
        KnowledgeRAGService.add_note(
            title='User1 Searchable', body='ANONSECRETERM', category='macro', user_id=self.user1.id,
        )

        res = KnowledgeRAGService.search('ANONSECRETERM', user=self.anonymous)
        titles = [r['title'] for r in res['results']]
        self.assertNotIn('User1 Searchable', titles)

    def test_anonymous_cannot_delete_own_note(self):
        """AnonymousUser cannot delete any note, even one with user_id=None."""
        note = KnowledgeRAGService.add_note(
            title='Global Note', body='global content', category='macro', user_id=None,
        )
        result = KnowledgeRAGService.delete_note(note['id'], user=self.anonymous)
        self.assertFalse(result)
        notes = KnowledgeRAGService._load_notes()
        self.assertTrue(any(n['id'] == note['id'] for n in notes))

    def test_unsaved_cannot_delete_global_note(self):
        """Unsaved User (id=None) cannot delete a global note (user_id=None)."""
        note = KnowledgeRAGService.add_note(
            title='Global Note', body='global content', category='macro', user_id=None,
        )
        result = KnowledgeRAGService.delete_note(note['id'], user=self.unsaved)
        self.assertFalse(result)
        notes = KnowledgeRAGService._load_notes()
        self.assertTrue(any(n['id'] == note['id'] for n in notes))

    def test_anonymous_cannot_delete_user_note(self):
        """AnonymousUser cannot delete another user's note."""
        note = KnowledgeRAGService.add_note(
            title='User1 Note', body='user1 content', category='macro', user_id=self.user1.id,
        )
        result = KnowledgeRAGService.delete_note(note['id'], user=self.anonymous)
        self.assertFalse(result)

    def test_anonymous_index_pruning_does_not_delete_user_chunks(self):
        """AnonymousUser indexing does not prune any user's private chunks."""
        self._set_legacy_flag(False)
        note_u1 = KnowledgeRAGService.add_note(
            title='User1 Note', body='user1 content', category='macro', user_id=self.user1.id,
        )
        # Index as user1 so their chunks exist
        index_rag_documents(user=self.user1, provider=self.provider, store=self.store)

        u1_chunks_before = KnowledgeChunk.objects.filter(user_id=self.user1.id)
        self.assertGreater(u1_chunks_before.count(), 0)

        # Now index as anonymous — should NOT prune user1's chunks
        index_rag_documents(user=self.anonymous, provider=self.provider, store=self.store)

        u1_chunks_after = KnowledgeChunk.objects.filter(user_id=self.user1.id)
        self.assertGreater(u1_chunks_after.count(), 0)

    def test_unsaved_index_pruning_does_not_delete_user_chunks(self):
        """Unsaved User (id=None) indexing does not prune any user's private chunks."""
        self._set_legacy_flag(False)
        note_u1 = KnowledgeRAGService.add_note(
            title='User1 Note', body='user1 content', category='macro', user_id=self.user1.id,
        )
        index_rag_documents(user=self.user1, provider=self.provider, store=self.store)

        u1_chunks_before = KnowledgeChunk.objects.filter(user_id=self.user1.id)
        self.assertGreater(u1_chunks_before.count(), 0)

        index_rag_documents(user=self.unsaved, provider=self.provider, store=self.store)

        u1_chunks_after = KnowledgeChunk.objects.filter(user_id=self.user1.id)
        self.assertGreater(u1_chunks_after.count(), 0)


class RagSecurityCacheCollisionTests(TestCase):
    """Regression tests for M-08 follow-up: id=None isolated callers must not share
    cache keys with trusted global (user=None) callers.

    The vulnerability: `list_documents` computed `isolate_uid=None` for both
    trusted global callers (user=None, isolate=False) and isolated id=None
    callers (AnonymousUser/unsaved User, isolate=True). This caused cache
    key collisions where an isolated caller could receive cached documents
    containing other users' private notes.
    """

    def setUp(self):
        from django.contrib.auth.models import AnonymousUser

        self.user1 = User.objects.create_user('cache_user_1', password='pw')
        self.user2 = User.objects.create_user('cache_user_2', password='pw')
        self.staff = User.objects.create_user('cache_staff', password='pw', is_staff=True)
        self.anonymous = AnonymousUser()
        self.unsaved = User(username='cache_unsaved')  # id=None, not saved
        self.settings = SystemGlobalSettings.get_settings()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        patcher = patch('apps.decision.rag._memory_root', return_value=root)
        patcher.start()
        self.addCleanup(patcher.stop)
        KnowledgeRAGService.clear_cache()

    def _set_legacy_flag(self, value: bool):
        self.settings.rag_per_user = value
        self.settings.save(update_fields=['rag_per_user'])

    def test_global_populates_cache_anonymous_does_not_receive_private_note(self):
        """Global user=None populates cache with a saved user's private note;
        AnonymousUser must NOT receive it (cache bypass for id=None isolated callers)."""
        self._set_legacy_flag(False)
        # Create a private note for user1
        KnowledgeRAGService.add_note(
            title='User1 Private Cache Test', body='PRIVATE_CACHE_SECRET',
            category='macro', user_id=self.user1.id,
        )
        # Create a global note
        KnowledgeRAGService.add_note(
            title='Global Cache Test Note', body='GLOBAL_CONTENT',
            category='macro', user_id=None,
        )

        # Trusted global caller (user=None) populates the cache — sees ALL notes
        global_docs = KnowledgeRAGService.list_documents(user=None)
        global_titles = [d['title'] for d in global_docs]
        self.assertIn('User1 Private Cache Test', global_titles)
        self.assertIn('Global Cache Test Note', global_titles)

        # Verify cache was populated
        self.assertGreater(len(KnowledgeRAGService._docs_cache), 0)

        # AnonymousUser (id=None, isolate=True) must NOT receive the private note
        # even though the global caller populated the cache first
        anon_docs = KnowledgeRAGService.list_documents(user=self.anonymous)
        anon_titles = [d['title'] for d in anon_docs]
        self.assertNotIn('User1 Private Cache Test', anon_titles)
        self.assertIn('Global Cache Test Note', anon_titles)

    def test_global_populates_cache_unsaved_does_not_receive_private_note(self):
        """Global user=None populates cache; unsaved User (id=None) must NOT receive
        the private note."""
        self._set_legacy_flag(False)
        KnowledgeRAGService.add_note(
            title='User2 Private Cache Test', body='PRIVATE_CACHE_SECRET_2',
            category='macro', user_id=self.user2.id,
        )
        KnowledgeRAGService.add_note(
            title='Global Note 2', body='GLOBAL_2',
            category='macro', user_id=None,
        )

        # Global caller populates cache
        global_docs = KnowledgeRAGService.list_documents(user=None)
        global_titles = [d['title'] for d in global_docs]
        self.assertIn('User2 Private Cache Test', global_titles)

        # Unsaved User (id=None, isolate=True) must NOT receive the private note
        unsaved_docs = KnowledgeRAGService.list_documents(user=self.unsaved)
        unsaved_titles = [d['title'] for d in unsaved_docs]
        self.assertNotIn('User2 Private Cache Test', unsaved_titles)
        self.assertIn('Global Note 2', unsaved_titles)

    def test_isolated_id_none_does_not_write_to_shared_cache(self):
        """Isolated id=None callers must not write to the shared docs/file caches."""
        self._set_legacy_flag(False)
        KnowledgeRAGService.add_note(
            title='Global Note 3', body='GLOBAL_3',
            category='macro', user_id=None,
        )

        # Clear cache first
        KnowledgeRAGService.clear_cache()
        self.assertEqual(len(KnowledgeRAGService._docs_cache), 0)
        self.assertEqual(len(KnowledgeRAGService._file_docs_cache), 0)

        # AnonymousUser call — should bypass cache entirely
        anon_docs = KnowledgeRAGService.list_documents(user=self.anonymous)
        self.assertIn('Global Note 3', [d['title'] for d in anon_docs])

        # Cache should remain empty — isolated id=None caller did NOT write to it
        self.assertEqual(len(KnowledgeRAGService._docs_cache), 0)
        self.assertEqual(len(KnowledgeRAGService._file_docs_cache), 0)

    def test_unsaved_does_not_write_to_shared_cache(self):
        """Unsaved User (id=None) call — should also bypass cache entirely."""
        self._set_legacy_flag(False)
        KnowledgeRAGService.add_note(
            title='Global Note 4', body='GLOBAL_4',
            category='macro', user_id=None,
        )

        KnowledgeRAGService.clear_cache()
        self.assertEqual(len(KnowledgeRAGService._docs_cache), 0)
        self.assertEqual(len(KnowledgeRAGService._file_docs_cache), 0)

        unsaved_docs = KnowledgeRAGService.list_documents(user=self.unsaved)
        self.assertIn('Global Note 4', [d['title'] for d in unsaved_docs])

        # Cache should remain empty
        self.assertEqual(len(KnowledgeRAGService._docs_cache), 0)
        self.assertEqual(len(KnowledgeRAGService._file_docs_cache), 0)

    def test_saved_nonstaff_users_remain_isolated_from_each_other(self):
        """Saved non-staff users with distinct ids remain isolated from each other."""
        self._set_legacy_flag(False)
        KnowledgeRAGService.add_note(
            title='User1 Secret', body='SECRET_U1', category='macro', user_id=self.user1.id,
        )
        KnowledgeRAGService.add_note(
            title='User2 Secret', body='SECRET_U2', category='macro', user_id=self.user2.id,
        )
        KnowledgeRAGService.add_note(
            title='Shared Global', body='SHARED', category='macro', user_id=None,
        )

        # User1 sees own + global, not user2's
        docs_u1 = KnowledgeRAGService.list_documents(user=self.user1)
        titles_u1 = [d['title'] for d in docs_u1]
        self.assertIn('User1 Secret', titles_u1)
        self.assertIn('Shared Global', titles_u1)
        self.assertNotIn('User2 Secret', titles_u1)

        # User2 sees own + global, not user1's
        docs_u2 = KnowledgeRAGService.list_documents(user=self.user2)
        titles_u2 = [d['title'] for d in docs_u2]
        self.assertIn('User2 Secret', titles_u2)
        self.assertIn('Shared Global', titles_u2)
        self.assertNotIn('User1 Secret', titles_u2)

    def test_saved_nonstaff_isolated_from_global_caller(self):
        """Saved non-staff users are isolated from global (user=None) callers —
        global callers see everything, but saved users only see their own + global."""
        self._set_legacy_flag(False)
        KnowledgeRAGService.add_note(
            title='User1 Private', body='P_U1', category='macro', user_id=self.user1.id,
        )
        KnowledgeRAGService.add_note(
            title='Global Shared', body='G_SHARED', category='macro', user_id=None,
        )

        # Global caller sees everything
        global_docs = KnowledgeRAGService.list_documents(user=None)
        global_titles = [d['title'] for d in global_docs]
        self.assertIn('User1 Private', global_titles)
        self.assertIn('Global Shared', global_titles)

        # Saved user1 sees own + global only
        docs_u1 = KnowledgeRAGService.list_documents(user=self.user1)
        titles_u1 = [d['title'] for d in docs_u1]
        self.assertIn('User1 Private', titles_u1)
        self.assertIn('Global Shared', titles_u1)

    def test_staff_retains_global_access(self):
        """Staff retains trusted global access (sees all notes)."""
        self._set_legacy_flag(False)
        KnowledgeRAGService.add_note(
            title='User1 Private Staff Test', body='P_U1_STAFF',
            category='macro', user_id=self.user1.id,
        )
        KnowledgeRAGService.add_note(
            title='User2 Private Staff Test', body='P_U2_STAFF',
            category='macro', user_id=self.user2.id,
        )

        docs_staff = KnowledgeRAGService.list_documents(user=self.staff)
        titles_staff = [d['title'] for d in docs_staff]
        self.assertIn('User1 Private Staff Test', titles_staff)
        self.assertIn('User2 Private Staff Test', titles_staff)

    def test_explicit_none_retains_trusted_global_behavior(self):
        """Explicit user=None retains trusted global behavior (sees all notes)."""
        self._set_legacy_flag(False)
        KnowledgeRAGService.add_note(
            title='User1 Private None Test', body='P_U1_NONE',
            category='macro', user_id=self.user1.id,
        )

        docs_none = KnowledgeRAGService.list_documents(user=None)
        titles_none = [d['title'] for d in docs_none]
        self.assertIn('User1 Private None Test', titles_none)

    def test_anonymous_search_does_not_leak_via_cache(self):
        """AnonymousUser search must not leak private notes via the docs cache."""
        self._set_legacy_flag(False)
        KnowledgeRAGService.add_note(
            title='User1 Searchable Cache Test', body='CACHESECRETERM',
            category='macro', user_id=self.user1.id,
        )

        # Global caller populates cache
        KnowledgeRAGService.list_documents(user=None)

        # Anonymous search should not find the private note
        res = KnowledgeRAGService.search('CACHESECRETERM', user=self.anonymous)
        titles = [r['title'] for r in res['results']]
        self.assertNotIn('User1 Searchable Cache Test', titles)
