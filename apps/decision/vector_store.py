"""Pluggable embedding providers and SQLite-backed vector store for hybrid RAG."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import time
import urllib.request
from array import array
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

from django.db import OperationalError
from django.db.models import Q

logger = logging.getLogger(__name__)


def _is_lock_error(exc: Exception) -> bool:
    """True для блокировок SQLite ('database is locked' / 'table is locked')."""
    text = str(exc).lower()
    return 'database is locked' in text or 'database table is locked' in text


def _retry_on_lock(fn, *, attempts: int = 5, delay_sec: float = 10.0):
    """Повтор операции БД при блокировке SQLite.

    При нескольких писателях (воркер, веб, индексация RAG) транзакция может
    получить мгновенный 'database is locked': SQLite не ждёт в сценарии
    «чтение переходит в запись, пока другой писатель ждёт своей очереди».
    Все обёрнутые операции идемпотентны — безопасно повторить с паузой.
    """
    for attempt in range(attempts):
        try:
            return fn()
        except OperationalError as exc:
            if not _is_lock_error(exc) or attempt == attempts - 1:
                raise
            logger.warning(
                "SQLite locked (попытка %d/%d), повтор через %.0f с: %s",
                attempt + 1, attempts, delay_sec, exc,
            )
            time.sleep(delay_sec)


def pack_embedding(vec: list[float]) -> bytes:
    """Pack a float vector into compact IEEE-754 float32 bytes."""
    if not vec:
        return b''
    return array('f', (float(x) for x in vec)).tobytes()


def unpack_embedding(blob: bytes | memoryview | None) -> list[float]:
    """Unpack float32 bytes back into a Python list of floats."""
    if not blob:
        return []
    arr = array('f')
    arr.frombytes(bytes(blob))
    return list(arr)


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """Compute cosine similarity between two equal-length float vectors."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for x, y in zip(a, b):
        dot += x * y
        norm_a += x * x
        norm_b += y * y
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return dot / (math.sqrt(norm_a) * math.sqrt(norm_b))


def chunk_text(text: str, max_chars: int = 1000, overlap: int = 150) -> list[str]:
    """Split text into overlapping character chunks."""
    cleaned = ' '.join((text or '').split())
    if not cleaned:
        return []
    max_chars = max(1, int(max_chars))
    if len(cleaned) <= max_chars:
        return [cleaned]
    overlap = max(0, min(int(overlap), max_chars - 1))
    step = max_chars - overlap
    chunks: list[str] = []
    start = 0
    total = len(cleaned)
    while start < total:
        end = min(total, start + max_chars)
        piece = cleaned[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= total:
            break
        start += step
    return chunks


def normalize_as_of(as_of: datetime | date | None) -> datetime | None:
    """Normalize a date or datetime cutoff into an aware UTC datetime."""
    if as_of is None:
        return None
    if isinstance(as_of, datetime):
        if as_of.tzinfo is None:
            return as_of.replace(tzinfo=timezone.utc)
        return as_of.astimezone(timezone.utc)
    if isinstance(as_of, date):
        return datetime(as_of.year, as_of.month, as_of.day, 23, 59, 59, 999999, tzinfo=timezone.utc)
    return None


def parse_doc_datetime(value: Any) -> datetime | None:
    """Parse a document published_at/date value into an aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, 0, 0, 0, tzinfo=timezone.utc)
    raw = str(value).strip()
    if not raw:
        return None
    try:
        iso = raw.replace('Z', '+00:00')
        parsed = datetime.fromisoformat(iso)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError:
        pass
    try:
        parsed_date = datetime.strptime(raw[:10], '%Y-%m-%d').date()
        return datetime(parsed_date.year, parsed_date.month, parsed_date.day, 0, 0, 0, tzinfo=timezone.utc)
    except ValueError:
        pass
    try:
        parsed_rfc = parsedate_to_datetime(raw)
        if parsed_rfc is None:
            return None
        if parsed_rfc.tzinfo is None:
            return parsed_rfc.replace(tzinfo=timezone.utc)
        return parsed_rfc.astimezone(timezone.utc)
    except (TypeError, ValueError, IndexError):
        return None


class EmbeddingProvider:
    """Base interface for text embedding providers."""

    model_name: str = 'none'

    def embed(
        self,
        texts: list[str],
        input_type: str | None = None,
    ) -> list[list[float]] | None:
        """Векторы для текстов.

        `input_type` — подсказка роли в поиске ('query' для запроса,
        'passage' для индексируемых документов). Асимметричные модели
        (например, NVIDIA NIM) требуют его, симметричные — игнорируют.
        """
        raise NotImplementedError


class NoopEmbeddingProvider(EmbeddingProvider):
    """Keyless fallback provider that disables vector embeddings without errors."""

    model_name: str = 'none'

    def embed(
        self,
        texts: list[str],
        input_type: str | None = None,
    ) -> list[list[float]] | None:
        return None


class OpenAIEmbeddingProvider(EmbeddingProvider):
    """OpenAI embeddings API provider."""

    def __init__(
        self,
        api_key: str,
        model_name: str = 'text-embedding-3-small',
        base_url: str | None = None,
        timeout: float = 20.0,
    ):
        self.api_key = (api_key or '').strip()
        self.model_name = model_name or 'text-embedding-3-small'
        self.base_url = (base_url or '').strip() or None
        self.timeout = timeout

    def embed(
        self,
        texts: list[str],
        input_type: str | None = None,
    ) -> list[list[float]] | None:
        if not texts:
            return []
        if not self.api_key:
            return None
        try:
            from openai import OpenAI

            client = OpenAI(api_key=self.api_key, base_url=self.base_url, timeout=self.timeout)
            resp = client.embeddings.create(model=self.model_name, input=texts)
            items = sorted(resp.data, key=lambda item: getattr(item, 'index', 0))
            return [list(item.embedding) for item in items]
        except Exception as exc:
            logger.warning("OpenAIEmbeddingProvider.embed failed: %s", exc)
            return None


class GoogleEmbeddingProvider(EmbeddingProvider):
    """Google Gemini embeddings API provider."""

    MAX_BATCH_SIZE = 100

    def __init__(self, api_key: str, model_name: str = 'text-embedding-004'):
        self.api_key = (api_key or '').strip()
        self.model_name = model_name or 'text-embedding-004'

    def embed(
        self,
        texts: list[str],
        input_type: str | None = None,
    ) -> list[list[float]] | None:
        if not texts:
            return []
        if not self.api_key:
            return None
        try:
            from google import genai

            client = genai.Client(api_key=self.api_key)
            vectors: list[list[float]] = []
            for start in range(0, len(texts), self.MAX_BATCH_SIZE):
                batch = texts[start:start + self.MAX_BATCH_SIZE]
                resp = client.models.embed_content(model=self.model_name, contents=batch)
                embeddings = getattr(resp, 'embeddings', None) or []
                if len(embeddings) != len(batch):
                    logger.warning(
                        "GoogleEmbeddingProvider.embed batch size mismatch: expected %d, got %d",
                        len(batch),
                        len(embeddings),
                    )
                    return None
                vectors.extend(list(emb.values) for emb in embeddings)
            return vectors
        except Exception as exc:
            logger.warning("GoogleEmbeddingProvider.embed failed: %s", exc)
            return None


class OpenAICompatEmbeddingProvider(EmbeddingProvider):
    """OpenAI-compatible /v1/embeddings HTTP provider (e.g. Ollama) using stdlib urllib."""

    def __init__(
        self,
        base_url: str = 'http://localhost:11434/v1',
        model_name: str = 'nomic-embed-text',
        api_key: str = '',
        timeout: float = 60.0,
    ):
        self.base_url = (base_url or 'http://localhost:11434/v1').rstrip('/')
        self.model_name = model_name or 'nomic-embed-text'
        self.api_key = (api_key or '').strip()
        self.timeout = timeout

    def embed(
        self,
        texts: list[str],
        input_type: str | None = None,
    ) -> list[list[float]] | None:
        if not texts:
            return []
        endpoint = self.base_url if self.base_url.endswith('/embeddings') else f"{self.base_url}/embeddings"
        payload = {'model': self.model_name, 'input': texts}
        if input_type:
            # Асимметричные модели (NVIDIA NIM) требуют input_type ('query' | 'passage').
            payload['input_type'] = input_type
        body = json.dumps(payload).encode('utf-8')
        headers = {'Content-Type': 'application/json'}
        if self.api_key:
            headers['Authorization'] = f"Bearer {self.api_key}"
        req = urllib.request.Request(endpoint, data=body, headers=headers, method='POST')
        req_timeout = self.timeout
        if input_type == 'query':
            raw_q_timeout = (os.environ.get('NAUTILUS_EMBEDDING_QUERY_TIMEOUT_SEC') or '').strip()
            try:
                q_timeout = float(raw_q_timeout) if raw_q_timeout else 8.0
            except ValueError:
                q_timeout = 8.0
            req_timeout = min(self.timeout, max(1.0, q_timeout))
        try:
            with urllib.request.urlopen(req, timeout=req_timeout) as resp:
                data = json.loads(resp.read().decode('utf-8'))
            items = data.get('data') or []
            items = sorted(items, key=lambda item: item.get('index', 0))
            return [list(item['embedding']) for item in items]
        except Exception as exc:
            logger.warning("OpenAICompatEmbeddingProvider.embed failed: %s", exc)
            return None


def _resolve_embedding_api_key(backend: str) -> str:
    explicit = (os.environ.get('NAUTILUS_EMBEDDING_API_KEY') or '').strip()
    if explicit:
        return explicit
    if backend == 'openai_compat':
        return ''
    if backend == 'google':
        key = (os.environ.get('GEMINI_API_KEY') or os.environ.get('GOOGLE_API_KEY') or '').strip()
        if key:
            return key
    elif backend == 'openai':
        key = (os.environ.get('OPENAI_API_KEY') or '').strip()
        if key:
            return key
    else:
        return ''
    try:
        from apps.decision.models import AdvisorCredential

        return (AdvisorCredential.get_key() or '').strip()
    except Exception:
        return ''


def get_embedding_provider() -> EmbeddingProvider:
    """Resolve configured embedding provider from environment; defaults to NoopEmbeddingProvider."""
    backend = (os.environ.get('NAUTILUS_EMBEDDING_BACKEND') or 'none').strip().lower()
    if not backend or backend == 'none':
        return NoopEmbeddingProvider()

    model = (os.environ.get('NAUTILUS_EMBEDDING_MODEL') or '').strip()
    base_url = (os.environ.get('NAUTILUS_EMBEDDING_BASE_URL') or '').strip()

    if backend == 'openai':
        api_key = _resolve_embedding_api_key('openai')
        if not api_key:
            return NoopEmbeddingProvider()
        return OpenAIEmbeddingProvider(
            api_key=api_key,
            model_name=model or 'text-embedding-3-small',
            base_url=base_url or None,
        )

    if backend == 'google':
        api_key = _resolve_embedding_api_key('google')
        if not api_key:
            return NoopEmbeddingProvider()
        return GoogleEmbeddingProvider(
            api_key=api_key,
            model_name=model or 'text-embedding-004',
        )

    if backend == 'openai_compat':
        api_key = _resolve_embedding_api_key('openai_compat')
        raw_timeout = (os.environ.get('NAUTILUS_EMBEDDING_TIMEOUT_SEC') or '').strip()
        try:
            timeout = float(raw_timeout) if raw_timeout else 60.0
        except ValueError:
            timeout = 60.0
        return OpenAICompatEmbeddingProvider(
            base_url=base_url or 'http://localhost:11434/v1',
            model_name=model or 'nomic-embed-text',
            api_key=api_key,
            timeout=timeout,
        )

    return NoopEmbeddingProvider()


class VectorStoreBackend:
    """Abstract interface for pluggable vector store backends."""

    def upsert_chunks(self, doc_id: str, chunks: list[dict]) -> int:
        raise NotImplementedError

    def delete_by_doc(self, doc_id: str) -> int:
        raise NotImplementedError

    def search_similar(
        self,
        query_vec: list[float],
        limit: int = 8,
        as_of: datetime | date | None = None,
        source: str | None = None,
        category: str | None = None,
        user_id: int | None = None,
        isolate_user: bool = False,
        embedding_model: str | None = None,
    ) -> list[dict]:
        raise NotImplementedError


class SQLiteVectorStore(VectorStoreBackend):
    """Django ORM / SQLite-backed vector store storing float32 blobs in KnowledgeChunk."""

    def upsert_chunks(self, doc_id: str, chunks: list[dict]) -> int:
        from apps.decision.models import KnowledgeChunk

        upserted = 0
        kept_indices: list[int] = []
        for idx, ch in enumerate(chunks):
            chunk_index = int(ch.get('chunk_index', idx))
            kept_indices.append(chunk_index)
            embedding = ch.get('embedding')
            blob = ch.get('embedding_blob')
            if embedding is not None:
                blob = pack_embedding(embedding)
                dim = len(embedding)
            elif blob:
                dim = int(ch.get('embedding_dim') or (len(bytes(blob)) // 4))
            else:
                blob = None
                dim = 0

            _retry_on_lock(lambda: KnowledgeChunk.objects.update_or_create(
                doc_id=doc_id,
                chunk_index=chunk_index,
                defaults={
                    'source': str(ch.get('source') or '')[:128],
                    'category': str(ch.get('category') or '')[:32],
                    'title': str(ch.get('title') or '')[:300],
                    'text': str(ch.get('text') or ''),
                    'url': str(ch.get('url') or '')[:500],
                    'published_at': ch.get('published_at'),
                    'user_id': ch.get('user_id'),
                    'content_hash': str(ch.get('content_hash') or '')[:64],
                    'embedding_model': str(ch.get('embedding_model') or '')[:80],
                    'embedding_dim': dim,
                    'embedding_blob': blob,
                },
            ))
            upserted += 1

        if kept_indices:
            _retry_on_lock(
                lambda: KnowledgeChunk.objects.filter(doc_id=doc_id)
                .exclude(chunk_index__in=kept_indices)
                .delete()
            )
        else:
            _retry_on_lock(
                lambda: KnowledgeChunk.objects.filter(doc_id=doc_id).delete()
            )
        return upserted

    def delete_by_doc(self, doc_id: str) -> int:
        from apps.decision.models import KnowledgeChunk

        deleted, _ = KnowledgeChunk.objects.filter(doc_id=doc_id).delete()
        return deleted

    def search_similar(
        self,
        query_vec: list[float],
        limit: int = 8,
        as_of: datetime | date | None = None,
        source: str | None = None,
        category: str | None = None,
        user_id: int | None = None,
        isolate_user: bool = False,
        embedding_model: str | None = None,
    ) -> list[dict]:
        if not query_vec:
            return []

        from apps.decision.models import KnowledgeChunk

        qs = KnowledgeChunk.objects.exclude(embedding_blob__isnull=True).exclude(embedding_dim=0)
        if embedding_model:
            qs = qs.filter(embedding_model=embedding_model)
        if source:
            qs = qs.filter(source=source)
        if category:
            qs = qs.filter(category=category)
        if isolate_user:
            if user_id is not None:
                qs = qs.filter(Q(user_id__isnull=True) | Q(user_id=user_id))
            else:
                qs = qs.filter(user_id__isnull=True)

        cutoff = normalize_as_of(as_of)
        if cutoff is not None:
            qs = qs.filter(published_at__lte=cutoff)

        best_by_doc: dict[str, dict] = {}
        for chunk in qs.iterator(chunk_size=256):
            vec = unpack_embedding(chunk.embedding_blob)
            sim = cosine_similarity(query_vec, vec)
            if sim <= 0.0:
                continue
            prev = best_by_doc.get(chunk.doc_id)
            if prev is None or sim > prev['score']:
                best_by_doc[chunk.doc_id] = {
                    'doc_id': chunk.doc_id,
                    'chunk_index': chunk.chunk_index,
                    'source': chunk.source,
                    'category': chunk.category,
                    'title': chunk.title,
                    'text': chunk.text,
                    'url': chunk.url,
                    'published_at': chunk.published_at,
                    'user_id': chunk.user_id,
                    'score': sim,
                }

        ranked = sorted(best_by_doc.values(), key=lambda item: item['score'], reverse=True)
        return ranked[:limit]


def get_vector_store() -> VectorStoreBackend:
    """Resolve configured vector store backend (default: sqlite)."""
    backend = (os.environ.get('VECTOR_STORE_BACKEND') or 'sqlite').strip().lower()
    if backend in ('', 'sqlite'):
        return SQLiteVectorStore()
    return SQLiteVectorStore()


def index_rag_documents(
    user=None,
    force: bool = False,
    provider: EmbeddingProvider | None = None,
    store: VectorStoreBackend | None = None,
) -> dict:
    """Index KnowledgeRAGService documents into KnowledgeChunk, skipping unchanged chunks."""
    from apps.decision.models import KnowledgeChunk
    from apps.decision.rag import KnowledgeRAGService

    resolved_provider = provider if provider is not None else get_embedding_provider()
    resolved_store = store if store is not None else get_vector_store()
    model_name = getattr(resolved_provider, 'model_name', 'none') or 'none'
    can_embed = not isinstance(resolved_provider, NoopEmbeddingProvider) and model_name != 'none'

    docs = KnowledgeRAGService.list_documents(user=user)
    chunks_indexed = 0
    chunks_skipped = 0
    error: str | None = None

    for doc in docs:
        doc_id = str(doc.get('id') or '')
        if not doc_id:
            continue
        title = str(doc.get('title') or '')
        text = str(doc.get('text') or '')
        pieces = chunk_text(text)
        if not pieces and title:
            pieces = [title]
        if not pieces:
            continue

        published_at = parse_doc_datetime(doc.get('published_at') or doc.get('date'))
        existing_map = {
            c.chunk_index: c
            for c in KnowledgeChunk.objects.filter(doc_id=doc_id)
        }

        to_embed_indices: list[int] = []
        to_embed_texts: list[str] = []
        chunk_records: list[dict] = []

        for idx, piece in enumerate(pieces):
            embed_input = f"{title}\n{piece}".strip() if title else piece
            content_hash = hashlib.sha256(embed_input.encode('utf-8')).hexdigest()
            existing = existing_map.get(idx)
            unchanged = (
                not force
                and existing is not None
                and existing.content_hash == content_hash
                and existing.embedding_model == model_name
                and (not can_embed or bool(existing.embedding_blob))
            )
            if unchanged:
                chunks_skipped += 1
                chunk_records.append({
                    'chunk_index': idx,
                    'source': doc.get('source', ''),
                    'category': doc.get('category', ''),
                    'title': title,
                    'text': piece,
                    'url': doc.get('url', ''),
                    'published_at': published_at,
                    'user_id': doc.get('user_id'),
                    'content_hash': content_hash,
                    'embedding_model': existing.embedding_model,
                    'embedding_dim': existing.embedding_dim,
                    'embedding_blob': existing.embedding_blob,
                    '_skip': True,
                })
            else:
                record = {
                    'chunk_index': idx,
                    'source': doc.get('source', ''),
                    'category': doc.get('category', ''),
                    'title': title,
                    'text': piece,
                    'url': doc.get('url', ''),
                    'published_at': published_at,
                    'user_id': doc.get('user_id'),
                    'content_hash': content_hash,
                    'embedding_model': model_name if can_embed else 'none',
                    'embedding': None,
                    '_skip': False,
                }
                to_embed_indices.append(len(chunk_records))
                to_embed_texts.append(embed_input)
                chunk_records.append(record)

        if not to_embed_indices:
            # Remove any stale trailing chunks if the document shrank
            if len(existing_map) > len(pieces):
                _retry_on_lock(
                    lambda: KnowledgeChunk.objects
                    .filter(doc_id=doc_id, chunk_index__gte=len(pieces))
                    .delete()
                )
            continue

        embed_failed = False
        if can_embed and to_embed_texts:
            try:
                vectors = resolved_provider.embed(to_embed_texts, input_type='passage')
                if vectors is None:
                    embed_failed = True
                    error = error or 'Embedding provider returned None'
                elif len(vectors) != len(to_embed_indices):
                    embed_failed = True
                    error = error or (
                        f"Embedding provider returned {len(vectors)} vectors "
                        f"for {len(to_embed_indices)} chunks"
                    )
                else:
                    for rec_pos, vec in zip(to_embed_indices, vectors):
                        chunk_records[rec_pos]['embedding'] = vec
            except Exception as exc:
                logger.warning("index_rag_documents embed failed for %s: %s", doc_id, exc)
                embed_failed = True
                error = str(exc)

        if embed_failed:
            continue

        resolved_store.upsert_chunks(doc_id, chunk_records)
        chunks_indexed += len(to_embed_indices)

    active_doc_ids = {str(d.get('id') or '') for d in docs if d.get('id')}
    prunable_qs = KnowledgeChunk.objects.filter(
        Q(doc_id__startswith='note:')
        | Q(doc_id__startswith='file:')
        | Q(doc_id__startswith='news:')
    )
    # Fail-closed: any non-staff user object (including id=None anonymous users)
    # always gets isolation. Staff and trusted user=None callers retain global access.
    from apps.decision.rag import KnowledgeRAGService

    if KnowledgeRAGService._should_isolate_for_user(user):
        caller_id = getattr(user, 'id', None)
        prunable_qs = prunable_qs.filter(Q(user_id__isnull=True) | Q(user_id=caller_id))

    existing_prunable_ids = set(prunable_qs.values_list('doc_id', flat=True).distinct())
    stale_doc_ids = sorted(existing_prunable_ids - active_doc_ids)
    if stale_doc_ids:
        if isinstance(resolved_store, SQLiteVectorStore):
            for start in range(0, len(stale_doc_ids), 500):
                prunable_qs.filter(doc_id__in=stale_doc_ids[start:start + 500]).delete()
        else:
            for stale_id in stale_doc_ids:
                resolved_store.delete_by_doc(stale_id)

    return {
        'docs': len(docs),
        'chunks_indexed': chunks_indexed,
        'chunks_skipped': chunks_skipped,
        'embedding_model': model_name,
        'error': error,
    }
