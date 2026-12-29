"""Local Knowledge RAG service over influencer transcripts, notes, and macro theses."""

from __future__ import annotations

import json
import re
import threading
import time
import uuid
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

from django.conf import settings


def _parse_doc_date(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value or '').strip()
    if not raw:
        return None
    try:
        return datetime.strptime(raw[:10], '%Y-%m-%d').date()
    except ValueError:
        pass
    try:
        return parsedate_to_datetime(raw).date()
    except (TypeError, ValueError, IndexError):
        pass
    for fmt in ('%a, %d %b %Y', '%d %b %Y'):
        try:
            return datetime.strptime(raw[:16].strip(), fmt).date()
        except ValueError:
            continue
    return None


def _freshness_weight(value, ref_date: date | datetime | None = None) -> float:
    parsed = _parse_doc_date(value)
    if parsed is None:
        return 0.0
    if isinstance(ref_date, datetime):
        ref = ref_date.date()
    elif isinstance(ref_date, date):
        ref = ref_date
    else:
        ref = date.today()
    return round(max(0.0, 1.0 - max(0, (ref - parsed).days) / 365.0), 3)


TOKEN_RE = re.compile(r'[a-zа-яё0-9]{2,}', re.IGNORECASE)
FILENAME_RE = re.compile(r'^(?P<date>\d{8})_\[?(?P<vid>[A-Za-z0-9_-]{6,})\]?_(?P<title>.+?)(?:\.txt)?$')
_NOISE_BRACKET_RE = re.compile(
    r'\[(?:музыка|music|аплодисменты|applause|смех|laughter)\]\s*',
    re.IGNORECASE,
)
_SEARCH_STOPWORDS = frozenset({
    'что', 'как', 'по', 'сейчас', 'где', 'когда', 'или', 'для', 'про', 'это',
    'на', 'из', 'от', 'об', 'за', 'под', 'над', 'ли', 'не', 'но', 'да', 'нет',
    'тут', 'там', 'вот', 'уже', 'еще', 'ещё', 'при', 'чем', 'кто', 'все', 'всё',
    'the', 'is', 'are', 'for', 'and', 'with', 'now', 'what', 'how', 'why',
})
_TUTORIAL_TITLE_HINTS = ('обучени', 'урок', 'курс', 'скринер', 'tutorial', 'course', 'screener', 'с нуля')
_SEARCH_TERM_VARIANTS = {
    'рынок': ('рынку', 'рынка', 'рынке', 'market'),
    'рынку': ('рынок', 'рынка', 'рынке', 'market'),
    'рынка': ('рынок', 'рынку', 'рынке', 'market'),
    'биткоин': ('биткоина', 'биткоину', 'btc', 'bitcoin'),
    'биткоину': ('биткоин', 'биткоина', 'btc', 'bitcoin'),
    'биткоина': ('биткоин', 'биткоину', 'btc', 'bitcoin'),
    'эфир': ('эфира', 'эфиру', 'eth', 'ethereum'),
    'эфиру': ('эфир', 'эфира', 'eth', 'ethereum'),
    'ставка': ('ставки', 'ставке', 'ставку', 'фрс', 'fed', 'rate'),
    'ставки': ('ставка', 'ставке', 'ставку', 'фрс', 'fed', 'rate'),
    'ставке': ('ставка', 'ставки', 'ставку', 'фрс', 'fed', 'rate'),
}


def _memory_root() -> Path:
    return Path(settings.BASE_DIR) / 'memory'


def _notes_path() -> Path:
    return _memory_root() / 'knowledge' / 'notes.json'


def _tokenize(text: str) -> list[str]:
    return [t.lower() for t in TOKEN_RE.findall(text or '')]


def _make_snippet(text: str, terms: list[str], max_len: int = 280) -> str:
    stripped = _NOISE_BRACKET_RE.sub('', text or '')
    clean = ' '.join(stripped.split())
    if not clean:
        return ''
    lower = clean.lower()
    pos = -1
    for term in terms:
        idx = lower.find(term)
        if idx != -1:
            pos = idx
            break
    if pos <= 0:
        return clean[:max_len] + ('...' if len(clean) > max_len else '')
    start = max(0, pos - 90)
    end = min(len(clean), start + max_len)
    prefix = '...' if start > 0 else ''
    suffix = '...' if end < len(clean) else ''
    return f"{prefix}{clean[start:end]}{suffix}"


def _select_diverse_results(
    scored_items: list[tuple[float, dict]],
    limit: int,
    max_per_source: int = 1,
) -> list[tuple[float, dict]]:
    """Prefer source diversity in top hits before filling extra slots from the same source."""
    if limit <= 0 or len(scored_items) <= 1 or max_per_source <= 0:
        return scored_items[:limit]
    selected: list[tuple[float, dict]] = []
    overflow: list[tuple[float, dict]] = []
    source_counts: dict[str, int] = {}
    for item in scored_items:
        src = str(item[1].get('source') or '').strip()
        cnt = source_counts.get(src, 0)
        if cnt < max_per_source:
            selected.append(item)
            source_counts[src] = cnt + 1
            if len(selected) >= limit:
                return selected
        else:
            overflow.append(item)
    for item in overflow:
        if len(selected) >= limit:
            break
        selected.append(item)
    return selected


class KnowledgeRAGService:
    """Zero-dependency hybrid keyword/phrase search over transcripts & user macro notes."""

    _DOCS_CACHE_TTL_SEC = 30.0
    _docs_cache_lock = threading.Lock()
    _docs_cache: dict[tuple, tuple[float, list[dict]]] = {}
    _file_docs_cache: dict[tuple, tuple[float, list[dict]]] = {}

    @classmethod
    def clear_cache(cls) -> None:
        with cls._docs_cache_lock:
            cls._docs_cache.clear()
            cls._file_docs_cache.clear()

    @classmethod
    def _should_isolate_for_user(cls, user) -> bool:
        """Determine if per-user isolation should be enforced for this caller.

        Fail-closed: only user=None is a trusted global caller. Any user object
        (including AnonymousUser or unsaved users with id=None) that is not
        staff must be isolated. Staff retain global access.
        """
        if user is None:
            return False  # trusted system caller
        if getattr(user, 'is_staff', False):
            return False  # staff retains global access
        return True  # any non-staff user object: always isolate (fail-closed)

    @classmethod
    def _docs_signature(cls, root: Path, isolate_uid: int | None, as_of) -> tuple:
        file_cnt = 0
        max_mtime_ns = 0
        if root.exists():
            for sub_name in ('knowledge', 'news', 'recent_frontman', 'recent_pifagortrade', 'youtube'):
                sub = root / sub_name
                if not sub.exists():
                    continue
                try:
                    for p in sub.rglob('*'):
                        if p.is_file() and p.suffix in ('.txt', '.json'):
                            st = p.stat()
                            file_cnt += 1
                            if st.st_mtime_ns > max_mtime_ns:
                                max_mtime_ns = st.st_mtime_ns
                except OSError:
                    pass
        geo_sig = (0, 0)
        try:
            from django.db.models import Count, Max
            from apps.market_data.models import GeopoliticalEvent

            agg = GeopoliticalEvent.objects.aggregate(max_id=Max('id'), cnt=Count('id'))
            geo_sig = (agg.get('max_id') or 0, agg.get('cnt') or 0)
        except Exception:
            geo_sig = (-1, -1)
        as_of_key = as_of.isoformat() if isinstance(as_of, (date, datetime)) else str(as_of or '')
        return (str(root), file_cnt, max_mtime_ns, geo_sig, isolate_uid, as_of_key)

    @classmethod
    def _load_notes(cls) -> list[dict]:
        path = _notes_path()
        if not path.exists():
            return []
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    @classmethod
    def add_note(cls, title: str, body: str, category: str = 'macro',
                 tags: str = '', user_id: int | None = None) -> dict:
        title = str(title or '').strip()
        body = str(body or '').strip()
        if not title or not body:
            raise ValueError("Заголовок и текст заметки обязательны.")
        cat = category if category in ('macro', 'influencer', 'thesis', 'news') else 'macro'
        note = {
            'id': uuid.uuid4().hex[:10],
            'title': title,
            'category': cat,
            'tags': [t.strip() for t in str(tags or '').split(',') if t.strip()],
            'body': body,
            'user_id': user_id,
            'created_at': datetime.now(timezone.utc).isoformat(),
        }
        path = _notes_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        notes = cls._load_notes()
        notes.insert(0, note)
        path.write_text(json.dumps(notes, ensure_ascii=False, indent=2), encoding='utf-8')
        cls.clear_cache()
        return note

    @classmethod
    def delete_note(cls, note_id: str, user=None) -> bool:
        notes = cls._load_notes()
        target = next((n for n in notes if str(n.get('id')) == str(note_id)), None)
        if target is None:
            return False
        if user is not None and not getattr(user, 'is_staff', False):
            owner_id = target.get('user_id')
            caller_id = getattr(user, 'id', None)
            # Non-staff may delete ONLY their own notes. The caller must have
            # a non-None id AND own the note. AnonymousUser/unsaved users
            # (caller_id=None) cannot delete any note, including global ones.
            if caller_id is None or owner_id != caller_id:
                return False
        kept = [n for n in notes if str(n.get('id')) != str(note_id)]
        if len(kept) == len(notes):
            return False
        _notes_path().write_text(json.dumps(kept, ensure_ascii=False, indent=2), encoding='utf-8')
        cls.clear_cache()
        try:
            from django.core.exceptions import ImproperlyConfigured
            from django.db import DatabaseError
            from apps.decision.vector_store import get_vector_store

            get_vector_store().delete_by_doc(f"note:{note_id}")
        except (DatabaseError, ImproperlyConfigured):
            pass
        except AssertionError as exc:
            if exc.__class__.__name__ != 'DatabaseOperationForbidden':
                raise
        return True

    @classmethod
    def _load_file_documents(
        cls,
        root: Path,
        isolate: bool,
        user_id: int | None,
    ) -> list[dict]:
        """Загружает файловый корпус (заметки, транскрипты, новости) без учёта as_of."""
        docs: list[dict] = []
        for note in cls._load_notes():
            if isolate and note.get('user_id') not in (None, user_id):
                continue
            created_raw = note.get('created_at', '')
            docs.append({
                'id': f"note:{note['id']}",
                'source': 'note',
                'category': note.get('category', 'macro'),
                'title': note.get('title', ''),
                'date': str(created_raw)[:10],
                'published_at': created_raw,
                'url': '',
                'tags': note.get('tags') or [],
                'text': note.get('body', ''),
                'user_id': note.get('user_id'),
            })
        yt_folders: list[tuple[Path, str]] = [
            (root / 'recent_frontman', '@crypto_frontman'),
            (root / 'recent_pifagortrade', '@Pifagortrade'),
            (root / 'knowledge', 'knowledge_file'),
        ]
        yt_custom_root = root / 'youtube'
        if yt_custom_root.exists():
            for sub in sorted(yt_custom_root.iterdir()):
                if sub.is_dir():
                    yt_folders.append((sub, f"youtube:{sub.name}"))

        for folder, source_label in yt_folders:
            if not folder.exists():
                continue
            for path in sorted(folder.rglob('*.txt'), key=lambda p: p.name, reverse=True):
                if path.name == 'downloaded_archive.txt' or 'raw_vtt' in path.parts:
                    # Служебные файлы yt-dlp не являются субтитрами.
                    continue
                try:
                    raw = path.read_text(encoding='utf-8', errors='replace')
                except Exception:
                    continue
                meta: dict = {}
                meta_path = path.with_suffix('.meta.json')
                if meta_path.exists():
                    try:
                        loaded_meta = json.loads(meta_path.read_text(encoding='utf-8'))
                        if isinstance(loaded_meta, dict):
                            meta = loaded_meta
                    except Exception:
                        meta = {}
                m = FILENAME_RE.match(path.name)
                vid_id = str(meta.get('video_id') or (m.group('vid') if m else '')).strip()
                pub_iso = str(meta.get('published_at_iso') or '').strip()
                up_date = str(meta.get('upload_date') or (m.group('date') if m else '')).strip()
                if pub_iso:
                    date_str = pub_iso[:10]
                    published_val = pub_iso
                    date_precision = 'exact'
                elif up_date and len(up_date) == 8 and up_date != '00000000' and up_date.isdigit():
                    date_str = f"{up_date[:4]}-{up_date[4:6]}-{up_date[6:8]}"
                    published_val = date_str
                    date_precision = 'day'
                else:
                    date_str = ''
                    published_val = ''
                    date_precision = 'approx'
                title = str(meta.get('title') or (m.group('title').strip() if m else path.stem)).strip()
                url = str(meta.get('url') or (f"https://www.youtube.com/watch?v={vid_id}" if vid_id else '')).strip()
                docs.append({
                    'id': f"file:{folder.name}/{path.name}",
                    'source': source_label,
                    'source_id': (
                        'yt_crypto_frontman' if folder.name == 'recent_frontman'
                        else ('yt_pifagortrade' if folder.name == 'recent_pifagortrade' else folder.name)
                    ),
                    'video_id': vid_id,
                    'category': 'thesis' if source_label == 'knowledge_file' else 'influencer',
                    'title': title,
                    'date': date_str,
                    'published_at': published_val,
                    'date_precision': date_precision,
                    'url': url,
                    'tags': [],
                    'text': raw,
                    'user_id': None,
                })

        news_dir = root / 'news'
        if news_dir.exists():
            for path in sorted(news_dir.glob('*.json')):
                try:
                    payload = json.loads(path.read_text(encoding='utf-8'))
                except Exception:
                    continue
                items = payload.get('items') if isinstance(payload, dict) else []
                src_name = payload.get('source_name', 'RSS') if isinstance(payload, dict) else 'RSS'
                src_id = payload.get('source_id', path.stem) if isinstance(payload, dict) else path.stem
                for idx, art in enumerate(items or []):
                    if not isinstance(art, dict):
                        continue
                    docs.append({
                        'id': f"news:{path.stem}:{idx}",
                        'source': art.get('source') or src_name,
                        'source_id': src_id,
                        'category': 'news',
                        'title': art.get('title', ''),
                        'date': str(art.get('published', ''))[:16],
                        'published_at': art.get('published', ''),
                        'date_precision': 'exact' if len(str(art.get('published', ''))) > 12 else 'day',
                        'url': art.get('url', ''),
                        'tags': ['новости', src_name],
                        'text': f"{art.get('title', '')}. {art.get('summary', '')}",
                        'user_id': None,
                    })
        return docs

    @classmethod
    def list_documents(cls, user=None, as_of: datetime | date | None = None) -> list[dict]:
        isolate = cls._should_isolate_for_user(user)
        isolate_uid = getattr(user, 'id', None) if isolate else None
        # Fail-closed: isolated callers with id=None (AnonymousUser, unsaved User)
        # produce isolate_uid=None, which collides with the trusted global caller
        # (user=None) who also uses isolate_uid=None in the cache key. Never share
        # cache entries between them — bypass both caches entirely for id=None
        # isolated callers.
        bypass_cache = isolate and isolate_uid is None
        root = _memory_root()
        sig = cls._docs_signature(root, isolate_uid, as_of)
        file_sig = (sig[0], sig[1], sig[2], sig[4])
        now_mono = time.monotonic()
        cached_files: list[dict] | None = None
        if not bypass_cache:
            with cls._docs_cache_lock:
                hit = cls._docs_cache.get(sig)
                if hit is not None and (now_mono - hit[0]) < cls._DOCS_CACHE_TTL_SEC:
                    return list(hit[1])
                f_hit = cls._file_docs_cache.get(file_sig)
                if f_hit is not None and (now_mono - f_hit[0]) < cls._DOCS_CACHE_TTL_SEC:
                    cached_files = list(f_hit[1])

        if cached_files is None:
            cached_files = cls._load_file_documents(root, isolate, isolate_uid)
            if not bypass_cache:
                with cls._docs_cache_lock:
                    if len(cls._file_docs_cache) > 16:
                        cls._file_docs_cache.clear()
                    cls._file_docs_cache[file_sig] = (time.monotonic(), list(cached_files))

        docs: list[dict] = list(cached_files)

        try:
            from apps.decision.vector_store import normalize_as_of
            from apps.market_data.models import GeopoliticalEvent

            geo_qs = GeopoliticalEvent.objects.all()
            geo_cutoff = normalize_as_of(as_of)
            if geo_cutoff is not None:
                geo_qs = geo_qs.filter(published_at__lte=geo_cutoff)

            for ev in geo_qs.order_by('-published_at')[:500]:
                pub = ev.published_at
                docs.append({
                    'id': f"geo:{ev.id}",
                    'source': ev.source or 'geopolitics',
                    'category': 'geopolitics',
                    'title': ev.title,
                    'date': pub.isoformat()[:16] if pub else '',
                    'published_at': pub,
                    'url': ev.url or '',
                    'tags': [t for t in (ev.region, ev.topic) if t],
                    'text': f"{ev.title}. {ev.summary}".strip(),
                    'user_id': None,
                })
        except Exception:
            pass

        if not bypass_cache:
            with cls._docs_cache_lock:
                if len(cls._docs_cache) > 16:
                    cls._docs_cache.clear()
                cls._docs_cache[sig] = (time.monotonic(), list(docs))
        return docs

    @classmethod
    def upload_text_document(cls, filename: str, raw_bytes: bytes) -> dict:
        if not raw_bytes:
            raise ValueError("Файл пуст.")
        if len(raw_bytes) > 2 * 1024 * 1024:
            raise ValueError("Максимальный размер файла — 2 МБ.")
        safe_name = Path(str(filename or 'document.txt')).name
        ext = Path(safe_name).suffix.lower()
        if ext not in ('.txt', '.md', '.vtt'):
            raise ValueError("Поддерживаются форматы: .txt, .md, .vtt")

        text = raw_bytes.decode('utf-8', errors='replace')
        if ext == '.vtt':
            from scripts.fetch_youtube_subs import clean_vtt_to_text
            text = clean_vtt_to_text(text)

        stem = re.sub(r'[^a-zA-Zа-яА-ЯёЁ0-9_-]+', '_', Path(safe_name).stem).strip('_') or 'doc'
        target_dir = _memory_root() / 'knowledge'
        target_dir.mkdir(parents=True, exist_ok=True)
        out_name = f"{datetime.now(timezone.utc).strftime('%Y%m%d')}_{uuid.uuid4().hex[:6]}_{stem[:50]}.txt"
        out_path = target_dir / out_name
        out_path.write_text(text, encoding='utf-8')
        cls.clear_cache()
        return {'filename': out_name, 'chars': len(text)}

    @classmethod
    def search(
        cls,
        query: str,
        limit: int = 8,
        source: str | None = None,
        category: str | None = None,
        user=None,
        as_of: datetime | date | None = None,
        embedding_provider=None,
        vector_store=None,
    ) -> dict:
        from apps.decision.vector_store import (
            NoopEmbeddingProvider,
            get_embedding_provider,
            get_vector_store,
            normalize_as_of,
            parse_doc_datetime,
        )

        all_docs = cls.list_documents(user=user, as_of=as_of)
        as_of_cutoff = normalize_as_of(as_of)
        if as_of_cutoff is not None:
            filtered_by_time: list[dict] = []
            for d in all_docs:
                doc_dt = parse_doc_datetime(d.get('published_at') or d.get('date'))
                if doc_dt is None or doc_dt > as_of_cutoff:
                    continue
                filtered_by_time.append(d)
            all_docs = filtered_by_time

        available_sources = sorted({str(d.get('source') or '') for d in all_docs if d.get('source')})
        available_categories = sorted({str(d.get('category') or '') for d in all_docs if d.get('category')})

        docs = all_docs
        if source:
            docs = [d for d in docs if str(d.get('source') or '') == source]
        if category:
            docs = [d for d in docs if str(d.get('category') or '') == category]

        notes_count = sum(1 for d in all_docs if d['source'] == 'note')
        news_count = sum(1 for d in all_docs if d['category'] == 'news')
        transcripts_count = sum(
            1 for d in all_docs if d['source'] != 'note' and d['category'] not in ('news', 'geopolitics')
        )

        q = str(query or '').strip()
        if not q:
            empty_hits = docs if source else [d for _, d in _select_diverse_results([(1.0, d) for d in docs], limit)]
            if source:
                empty_hits = docs[:limit]
            return {
                'query': '',
                'source_filter': source or '',
                'category_filter': category or '',
                'available_sources': available_sources,
                'available_categories': available_categories,
                'total_docs': len(all_docs),
                'filtered_docs': len(docs),
                'notes_count': notes_count,
                'news_count': news_count,
                'transcripts_count': transcripts_count,
                'results': [
                    {
                        'id': d['id'],
                        'source': d['source'],
                        'category': d['category'],
                        'title': d['title'],
                        'date': d['date'],
                        'url': d['url'],
                        'score': 1.0,
                        'freshness_weight': _freshness_weight(d.get('published_at') or d.get('date'), ref_date=as_of),
                        'snippet': _make_snippet(d['text'], [], 240),
                    }
                    for d in empty_hits[:limit]
                ],
                'deduped': 0,
                'citations': [
                    {'title': d['title'], 'source': d['source'], 'date': d['date'], 'url': d['url']}
                    for d in empty_hits[:limit]
                ],
            }

        raw_terms = list(dict.fromkeys(_tokenize(q)))
        content_terms = [t for t in raw_terms if t not in _SEARCH_STOPWORDS]
        terms = content_terms or raw_terms
        q_lower = q.lower()
        wants_tutorial = any(hint in q_lower for hint in _TUTORIAL_TITLE_HINTS)
        scored = []
        for idx, doc in enumerate(docs):
            title_l = doc['title'].lower()
            text_l = doc['text'].lower()
            tags_l = ' '.join(doc.get('tags') or []).lower()

            score = 0.0
            if q_lower in title_l:
                score += 10.0
            elif q_lower in text_l:
                score += 4.0

            matched_terms = 0
            for term in terms:
                variants = (term, *_SEARCH_TERM_VARIANTS.get(term, ()))
                in_title = any(v in title_l or v in tags_l for v in variants)
                cnt = max((text_l.count(v) for v in variants), default=0)
                if in_title or cnt > 0:
                    matched_terms += 1
                    score += (5.0 if in_title else 0.0) + min(cnt, 4) * 1.2

            if score <= 0:
                continue

            # Coverage bonus + real-date freshness boost (plus small tie-breaker)
            if terms:
                score += (matched_terms / len(terms)) * 3.0
            freshness = _freshness_weight(doc.get('published_at') or doc.get('date'), ref_date=as_of)
            score += freshness * 2.5 + max(0.0, 0.5 - idx * 0.005)

            if not wants_tutorial and any(hint in title_l for hint in _TUTORIAL_TITLE_HINTS):
                score *= 0.55

            scored.append((score, doc))

        original_count = len(scored)
        seen = set()
        deduped = []
        for score, doc in sorted(scored, key=lambda item: item[0], reverse=True):
            key = (str(doc.get('title') or '').lower().strip(), str(doc.get('source') or ''))
            if key in seen:
                continue
            seen.add(key)
            deduped.append((score, doc))
        kw_scored = deduped
        deduped_count = original_count - len(kw_scored)

        # Optional semantic vector search channel with silent fallback
        vec_hits: list[dict] = []
        provider = embedding_provider if embedding_provider is not None else get_embedding_provider()
        provider_model = getattr(provider, 'model_name', 'none') or 'none'
        if not isinstance(provider, NoopEmbeddingProvider) and provider_model != 'none':
            try:
                query_vecs = provider.embed([q], input_type='query')
            except Exception:
                query_vecs = None
            if query_vecs and len(query_vecs) > 0 and query_vecs[0]:
                isolate = cls._should_isolate_for_user(user)
                uid = getattr(user, 'id', None) if user is not None else None
                store = vector_store if vector_store is not None else get_vector_store()
                try:
                    vec_hits = store.search_similar(
                        query_vec=query_vecs[0],
                        limit=max(limit * 3, 24),
                        as_of=as_of,
                        source=source,
                        category=category,
                        user_id=uid,
                        isolate_user=isolate,
                        embedding_model=provider_model,
                    )
                except Exception:
                    vec_hits = []

        if vec_hits:
            # Hybrid RRF fusion: w_kw / (60 + rank_kw) + w_vec / (60 + rank_vec) + 0.005 * freshness
            w_kw = 1.0
            w_vec = 1.0
            rrf_k = 60.0

            docs_by_id = {d['id']: d for d in docs}
            kw_ranks: dict[str, int] = {}
            for rank, (_, doc) in enumerate(kw_scored, start=1):
                kw_ranks[doc['id']] = rank

            vec_ranks: dict[str, int] = {}
            vec_docs: dict[str, dict] = {}
            vec_rank = 0
            for hit in vec_hits:
                did = hit['doc_id']
                if as_of_cutoff is not None:
                    hit_dt = parse_doc_datetime(hit.get('published_at'))
                    if hit_dt is None or hit_dt > as_of_cutoff:
                        continue
                vec_rank += 1
                vec_ranks[did] = vec_rank
                if did in docs_by_id:
                    vec_docs[did] = docs_by_id[did]
                else:
                    pub = hit.get('published_at')
                    vec_docs[did] = {
                        'id': did,
                        'source': hit.get('source', ''),
                        'category': hit.get('category', ''),
                        'title': hit.get('title', ''),
                        'date': pub.isoformat()[:16] if hasattr(pub, 'isoformat') else '',
                        'published_at': pub,
                        'url': hit.get('url', ''),
                        'tags': [],
                        'text': hit.get('text', ''),
                    }

            candidate_ids = list(dict.fromkeys([*kw_ranks.keys(), *vec_ranks.keys()]))
            fused: list[tuple[float, dict]] = []
            for did in candidate_ids:
                doc = docs_by_id.get(did) or vec_docs[did]
                rrf_score = 0.0
                if did in kw_ranks:
                    rrf_score += w_kw / (rrf_k + kw_ranks[did])
                if did in vec_ranks:
                    rrf_score += w_vec / (rrf_k + vec_ranks[did])
                rrf_score += 0.005 * _freshness_weight(
                    doc.get('published_at') or doc.get('date', ''),
                    ref_date=as_of,
                )
                fused.append((rrf_score, doc))

            fused_seen = set()
            final_scored: list[tuple[float, dict]] = []
            for sc, doc in sorted(fused, key=lambda item: item[0], reverse=True):
                key = (str(doc.get('title') or '').lower().strip(), str(doc.get('source') or ''))
                if key in fused_seen:
                    continue
                fused_seen.add(key)
                final_scored.append((sc, doc))
            score_decimals = 4
        else:
            final_scored = kw_scored
            score_decimals = 2

        selected_scored = final_scored[:limit] if source else _select_diverse_results(final_scored, limit)

        return {
            'query': q,
            'source_filter': source or '',
            'category_filter': category or '',
            'available_sources': available_sources,
            'available_categories': available_categories,
            'total_docs': len(all_docs),
            'filtered_docs': len(docs),
            'notes_count': notes_count,
            'news_count': news_count,
            'transcripts_count': transcripts_count,
            'results': [
                {
                    'id': doc['id'],
                    'source': doc['source'],
                    'category': doc['category'],
                    'title': doc['title'],
                    'date': doc['date'],
                    'url': doc['url'],
                    'score': round(score, score_decimals),
                    'freshness_weight': _freshness_weight(doc.get('published_at') or doc.get('date'), ref_date=as_of),
                    'snippet': _make_snippet(doc['text'], terms, 280),
                }
                for score, doc in selected_scored
            ],
            'deduped': deduped_count,
            'citations': [
                {
                    'title': doc['title'], 'source': doc['source'],
                    'date': doc['date'], 'url': doc['url'],
                }
                for _, doc in selected_scored
            ],
        }
