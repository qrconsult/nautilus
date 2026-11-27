"""External knowledge sources manager: YouTube channels & RSS news feeds."""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import socket
import subprocess
import sys
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from django.conf import settings

logger = logging.getLogger(__name__)

HTML_TAG_RE = re.compile(r'<[^>]+>')

DEFAULT_SOURCES = [
    {
        'id': 'yt_crypto_frontman',
        'kind': 'youtube',
        'name': '@crypto_frontman',
        'url': 'https://www.youtube.com/@crypto_frontman/videos',
        'folder': 'recent_frontman',
        'builtin': True,
    },
    {
        'id': 'yt_pifagortrade',
        'kind': 'youtube',
        'name': '@Pifagortrade',
        'url': 'https://www.youtube.com/@Pifagortrade/videos',
        'folder': 'recent_pifagortrade',
        'builtin': True,
    },
    {
        'id': 'rss_coindesk',
        'kind': 'rss',
        'name': 'CoinDesk',
        'url': 'https://www.coindesk.com/arc/outboundfeeds/rss/',
        'builtin': True,
    },
    {
        'id': 'rss_cointelegraph',
        'kind': 'rss',
        'name': 'Cointelegraph',
        'url': 'https://cointelegraph.com/rss',
        'builtin': True,
    },
    {
        'id': 'rss_forklog',
        'kind': 'rss',
        'name': 'ForkLog (RU)',
        'url': 'https://forklog.com/feed/',
        'builtin': True,
    },
    {
        'id': 'rss_bitsmedia',
        'kind': 'rss',
        'name': 'Bits.media (RU)',
        'url': 'https://bits.media/rss2/',
        'builtin': True,
    },
    {
        'id': 'rss_incrypted',
        'kind': 'rss',
        'name': 'Incrypted (RU)',
        'url': 'https://incrypted.com/feed/',
        'builtin': True,
    },
    {
        'id': 'rss_eia_energy',
        'kind': 'rss',
        'name': 'EIA Today in Energy',
        'url': 'https://www.eia.gov/rss/todayinenergy.xml',
        'builtin': True,
    },
    {
        'id': 'rss_oilprice',
        'kind': 'rss',
        'name': 'OilPrice.com',
        'url': 'https://oilprice.com/rss/main',
        'builtin': True,
    },
    {
        'id': 'rss_fed_monetary',
        'kind': 'rss',
        'name': 'Federal Reserve Monetary Policy',
        'url': 'https://www.federalreserve.gov/feeds/press_monetary.xml',
        'builtin': True,
    },
]


def _memory_root() -> Path:
    return Path(settings.BASE_DIR) / 'memory'


def _sources_path() -> Path:
    return _memory_root() / 'knowledge' / 'sources.json'


def _news_dir() -> Path:
    return _memory_root() / 'news'


def _is_safe_public_http_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host in ('localhost', '127.0.0.1', '0.0.0.0', '::1'):
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return False
    except ValueError:
        try:
            resolved = socket.gethostbyname(host)
            ip = ipaddress.ip_address(resolved)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                return False
        except Exception:
            pass
    return True


def _strip_html(text: str) -> str:
    return ' '.join(HTML_TAG_RE.sub(' ', text or '').split())


def parse_rss_or_atom(xml_bytes: bytes, source_name: str, limit: int = 15) -> list[dict]:
    root = ET.fromstring(xml_bytes)
    items: list[dict] = []

    # RSS 2.0 (<rss><channel><item>)
    rss_items = root.findall('.//item')
    if rss_items:
        for item in rss_items[:limit]:
            title = _strip_html(item.findtext('title') or '')
            link = (item.findtext('link') or '').strip()
            desc = _strip_html(item.findtext('description') or '')
            pub = (item.findtext('pubDate') or '').strip()
            if not title:
                continue
            items.append({
                'title': title,
                'url': link,
                'summary': desc[:600],
                'published': pub[:40],
                'source': source_name,
            })
        return items

    # Atom (<feed><entry>)
    ns = {'atom': 'http://www.w3.org/2005/Atom'}
    entries = root.findall('.//atom:entry', ns) or root.findall('.//entry')
    for entry in entries[:limit]:
        title = _strip_html(
            entry.findtext('atom:title', namespaces=ns) or entry.findtext('title') or ''
        )
        link_el = entry.find('atom:link', ns) or entry.find('link')
        link = link_el.get('href', '').strip() if link_el is not None else ''
        summary = _strip_html(
            entry.findtext('atom:summary', namespaces=ns)
            or entry.findtext('atom:content', namespaces=ns)
            or entry.findtext('summary')
            or ''
        )
        pub = (
            entry.findtext('atom:updated', namespaces=ns)
            or entry.findtext('atom:published', namespaces=ns)
            or entry.findtext('updated')
            or ''
        ).strip()
        if not title:
            continue
        items.append({
            'title': title,
            'url': link,
            'summary': summary[:600],
            'published': pub[:40],
            'source': source_name,
        })
    return items


class KnowledgeSourcesService:
    @classmethod
    def list_sources(cls) -> list[dict]:
        path = _sources_path()
        if not path.exists():
            return [dict(s) for s in DEFAULT_SOURCES]
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(data, list):
                return [dict(s) for s in DEFAULT_SOURCES]
            existing_ids = {s.get('id') for s in data if isinstance(s, dict)}
            merged = list(data)
            for default_src in DEFAULT_SOURCES:
                if default_src['id'] not in existing_ids:
                    merged.append(dict(default_src))
            return merged
        except Exception:
            return [dict(s) for s in DEFAULT_SOURCES]

    @classmethod
    def _save_sources(cls, sources: list[dict]) -> None:
        path = _sources_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(sources, ensure_ascii=False, indent=2), encoding='utf-8')

    @classmethod
    def add_source(cls, kind: str, name: str, url: str) -> dict:
        kind = str(kind or '').strip().lower()
        name = str(name or '').strip()
        url = str(url or '').strip()
        if kind not in ('youtube', 'rss'):
            raise ValueError("Тип источника должен быть 'youtube' или 'rss'.")
        if not name or not url:
            raise ValueError("Укажите название и URL источника.")
        if kind == 'youtube' and url.startswith('@'):
            url = f"https://www.youtube.com/{url}/videos"
        if not _is_safe_public_http_url(url):
            raise ValueError("URL должен быть публичным http:// или https:// адресом.")

        sources = cls.list_sources()
        src = {
            'id': f"{kind}_{uuid.uuid4().hex[:8]}",
            'kind': kind,
            'name': name,
            'url': url,
            'builtin': False,
        }
        if kind == 'youtube':
            src['folder'] = f"youtube/{src['id']}"
        sources.append(src)
        cls._save_sources(sources)
        return src

    @classmethod
    def remove_source(cls, source_id: str) -> bool:
        sources = cls.list_sources()
        kept = [s for s in sources if s.get('id') != source_id]
        if len(kept) == len(sources):
            return False
        cls._save_sources(kept)
        return True

    @classmethod
    def sync_rss_source(cls, source: dict, limit: int = 15) -> int:
        url = source.get('url', '')
        if not _is_safe_public_http_url(url):
            raise ValueError(f"Недопустимый URL для RSS: {url}")
        req = urllib.request.Request(
            url,
            headers={'User-Agent': 'NautilusTerminal/1.0 (+https://localhost)'},
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            raw = resp.read(2_000_000)
        articles = parse_rss_or_atom(raw, source.get('name', 'RSS'), limit=limit)
        out_dir = _news_dir()
        out_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            'source_id': source['id'],
            'source_name': source.get('name', 'RSS'),
            'synced_at': datetime.now(timezone.utc).isoformat(),
            'items': articles,
        }
        (out_dir / f"{source['id']}.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding='utf-8',
        )
        return len(articles)

    @classmethod
    def sync_youtube_source(cls, source: dict, limit: int = 5) -> str:
        folder = source.get('folder') or f"youtube/{source['id']}"
        out_dir = _memory_root() / folder
        script_path = Path(settings.BASE_DIR) / 'scripts' / 'fetch_youtube_subs.py'
        cmd = [
            sys.executable,
            str(script_path),
            '--url',
            source['url'],
            '--out',
            str(out_dir),
            '--limit',
            str(max(1, min(int(limit), 25))),
        ]
        if source.get('api_only'):
            cmd.append('--api-only')
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=240,
        )
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or 'Ошибка yt-dlp').strip()[:300])
        return (proc.stdout or 'OK').strip()[-240:]

    @classmethod
    def sync_one(cls, source_id: str, limit: int = 15) -> dict:
        sources = cls.list_sources()
        src = next((s for s in sources if s.get('id') == source_id), None)
        if not src:
            raise ValueError(f"Источник '{source_id}' не найден.")
        if src['kind'] == 'rss':
            cnt = cls.sync_rss_source(src, limit=limit)
            return {'id': src['id'], 'name': src['name'], 'count': cnt}
        if src['kind'] == 'youtube':
            msg = cls.sync_youtube_source(src, limit=min(limit, 8))
            return {'id': src['id'], 'name': src['name'], 'status': msg}
        raise ValueError(f"Неизвестный тип источника: {src['kind']}")

    @classmethod
    def sync_all(cls, kinds: tuple[str, ...] = ('rss',), limit: int = 15) -> dict:
        sources = cls.list_sources()
        synced = []
        errors = []
        for src in sources:
            if src.get('kind') not in kinds:
                continue
            try:
                if src['kind'] == 'rss':
                    cnt = cls.sync_rss_source(src, limit=limit)
                    synced.append({'id': src['id'], 'name': src['name'], 'count': cnt})
                elif src['kind'] == 'youtube':
                    msg = cls.sync_youtube_source(src, limit=min(limit, 8))
                    synced.append({'id': src['id'], 'name': src['name'], 'status': msg})
            except Exception as exc:
                errors.append(f"{src.get('name')}: {exc}")
        return {'synced': synced, 'errors': errors}
