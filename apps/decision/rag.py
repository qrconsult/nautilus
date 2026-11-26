"""Local Knowledge RAG service over influencer transcripts, notes, and macro theses."""

from __future__ import annotations

import json
import re
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

from django.conf import settings

def _freshness_weight(value) -> float:
    raw = str(value or '')[:10]
    try:
        parsed = datetime.strptime(raw, '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return 0.0
    return round(max(0.0, 1.0 - (date.today() - parsed).days / 365.0), 3)


TOKEN_RE = re.compile(r'[a-zа-яё0-9]{2,}', re.IGNORECASE)
FILENAME_RE = re.compile(r'^(?P<date>\d{8})_\[?(?P<vid>[A-Za-z0-9_-]{6,})\]?_(?P<title>.+?)(?:\.txt)?$')


def _memory_root() -> Path:
    return Path(settings.BASE_DIR) / 'memory'


def _notes_path() -> Path:
    return _memory_root() / 'knowledge' / 'notes.json'


def _tokenize(text: str) -> list[str]:
    return [t.lower() for t in TOKEN_RE.findall(text or '')]


def _make_snippet(text: str, terms: list[str], max_len: int = 280) -> str:
    clean = ' '.join((text or '').split())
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


class KnowledgeRAGService:
    """Zero-dependency hybrid keyword/phrase search over transcripts & user macro notes."""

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
        return note

    @classmethod
    def delete_note(cls, note_id: str) -> bool:
        notes = cls._load_notes()
        kept = [n for n in notes if str(n.get('id')) != str(note_id)]
        if len(kept) == len(notes):
            return False
        _notes_path().write_text(json.dumps(kept, ensure_ascii=False, indent=2), encoding='utf-8')
        return True

    @classmethod
    def list_documents(cls, user=None) -> list[dict]:
        docs: list[dict] = []
        isolate = False
        if user is not None and getattr(user, 'id', None):
            from apps.accounts.models import SystemGlobalSettings

            isolate = SystemGlobalSettings.get_settings().rag_per_user
        for note in cls._load_notes():
            if isolate and note.get('user_id') not in (None, user.id):
                continue
            docs.append({
                'id': f"note:{note['id']}",
                'source': 'note',
                'category': note.get('category', 'macro'),
                'title': note.get('title', ''),
                'date': str(note.get('created_at', ''))[:10],
                'url': '',
                'tags': note.get('tags') or [],
                'text': note.get('body', ''),
            })

        root = _memory_root()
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
                try:
                    raw = path.read_text(encoding='utf-8', errors='replace')
                except Exception:
                    continue
                m = FILENAME_RE.match(path.name)
                if m:
                    d_raw = m.group('date')
                    date_str = f"{d_raw[:4]}-{d_raw[4:6]}-{d_raw[6:8]}"
                    vid_id = m.group('vid')
                    title = m.group('title').strip()
                    url = f"https://www.youtube.com/watch?v={vid_id}"
                else:
                    date_str = ''
                    title = path.stem
                    url = ''
                docs.append({
                    'id': f"file:{folder.name}/{path.name}",
                    'source': source_label,
                    'category': 'thesis' if source_label == 'knowledge_file' else 'influencer',
                    'title': title,
                    'date': date_str,
                    'url': url,
                    'tags': [],
                    'text': raw,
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
                for idx, art in enumerate(items or []):
                    if not isinstance(art, dict):
                        continue
                    docs.append({
                        'id': f"news:{path.stem}:{idx}",
                        'source': art.get('source') or src_name,
                        'category': 'news',
                        'title': art.get('title', ''),
                        'date': str(art.get('published', ''))[:16],
                        'url': art.get('url', ''),
                        'tags': ['новости', src_name],
                        'text': f"{art.get('title', '')}. {art.get('summary', '')}",
                    })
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
        return {'filename': out_name, 'chars': len(text)}

    @classmethod
    def search(
        cls,
        query: str,
        limit: int = 8,
        source: str | None = None,
        category: str | None = None,
        user=None,
    ) -> dict:
        all_docs = cls.list_documents(user=user)
        available_sources = sorted({str(d.get('source') or '') for d in all_docs if d.get('source')})
        available_categories = sorted({str(d.get('category') or '') for d in all_docs if d.get('category')})

        docs = all_docs
        if source:
            docs = [d for d in docs if str(d.get('source') or '') == source]
        if category:
            docs = [d for d in docs if str(d.get('category') or '') == category]

        q = str(query or '').strip()
        if not q:
            return {
                'query': '',
                'source_filter': source or '',
                'category_filter': category or '',
                'available_sources': available_sources,
                'available_categories': available_categories,
                'total_docs': len(all_docs),
                'filtered_docs': len(docs),
                'notes_count': sum(1 for d in all_docs if d['source'] == 'note'),
                'news_count': sum(1 for d in all_docs if d['category'] == 'news'),
                'transcripts_count': sum(1 for d in all_docs if d['source'] != 'note' and d['category'] != 'news'),
                'results': [
                    {
                        'id': d['id'],
                        'source': d['source'],
                        'category': d['category'],
                        'title': d['title'],
                        'date': d['date'],
                        'url': d['url'],
                        'score': 1.0,
                        'freshness_weight': _freshness_weight(d['date']),
                        'snippet': _make_snippet(d['text'], [], 240),
                    }
                    for d in docs[:limit]
                ],
                'deduped': 0,
                'citations': [
                    {'title': d['title'], 'source': d['source'], 'date': d['date'], 'url': d['url']}
                    for d in docs[:limit]
                ],
            }

        terms = list(dict.fromkeys(_tokenize(q)))
        q_lower = q.lower()
        scored = []
        for idx, doc in enumerate(docs):
            title_l = doc['title'].lower()
            text_l = doc['text'].lower()
            tags_l = ' '.join(doc.get('tags') or []).lower()

            score = 0.0
            if q_lower in title_l:
                score += 10.0
            if q_lower in text_l:
                score += 6.0

            matched_terms = 0
            for term in terms:
                in_title = term in title_l or term in tags_l
                cnt = text_l.count(term)
                if in_title or cnt > 0:
                    matched_terms += 1
                    score += (4.0 if in_title else 0.0) + min(cnt, 8) * 1.2

            if score <= 0:
                continue

            # Coverage bonus + slight recency bonus
            if terms:
                score += (matched_terms / len(terms)) * 3.0
            score += max(0.0, 1.5 - idx * 0.03)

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
        scored = deduped
        deduped_count = original_count - len(scored)
        return {
            'query': q,
            'source_filter': source or '',
            'category_filter': category or '',
            'available_sources': available_sources,
            'available_categories': available_categories,
            'total_docs': len(all_docs),
            'filtered_docs': len(docs),
            'notes_count': sum(1 for d in all_docs if d['source'] == 'note'),
            'news_count': sum(1 for d in all_docs if d['category'] == 'news'),
            'transcripts_count': sum(1 for d in all_docs if d['source'] != 'note' and d['category'] != 'news'),
            'results': [
                {
                    'id': doc['id'],
                    'source': doc['source'],
                    'category': doc['category'],
                    'title': doc['title'],
                    'date': doc['date'],
                    'url': doc['url'],
                    'score': round(score, 2),
                    'freshness_weight': _freshness_weight(doc['date']),
                    'snippet': _make_snippet(doc['text'], terms, 280),
                }
                for score, doc in scored[:limit]
            ],
            'deduped': deduped_count,
            'citations': [
                {
                    'title': doc['title'], 'source': doc['source'],
                    'date': doc['date'], 'url': doc['url'],
                }
                for _, doc in scored[:limit]
            ],
        }
