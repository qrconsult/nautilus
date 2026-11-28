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


def _disabled_sources_path() -> Path:
    return _memory_root() / 'knowledge' / 'disabled_sources.json'


def _load_disabled_sources() -> set[str]:
    path = _disabled_sources_path()
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(data, list):
            return {str(x) for x in data if x}
    except (OSError, ValueError, TypeError):
        pass
    return set()


def _save_disabled_sources(ids: set[str]) -> None:
    path = _disabled_sources_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(sorted(ids), ensure_ascii=False, indent=2), encoding='utf-8'
    )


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
        disabled = _load_disabled_sources()
        path = _sources_path()
        if not path.exists():
            return [dict(s) for s in DEFAULT_SOURCES if s['id'] not in disabled]
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
            if not isinstance(data, list):
                data = []
            existing_ids = {s.get('id') for s in data if isinstance(s, dict)}
            merged = [s for s in data if isinstance(s, dict) and s.get('id') not in disabled]
            for default_src in DEFAULT_SOURCES:
                if default_src['id'] not in existing_ids and default_src['id'] not in disabled:
                    merged.append(dict(default_src))
            return merged
        except Exception:
            return [dict(s) for s in DEFAULT_SOURCES if s['id'] not in disabled]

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
        source_id = str(source_id or '').strip()
        if not source_id:
            return False
        known = {s.get('id') for s in cls.list_sources()}
        all_known = known | {s['id'] for s in DEFAULT_SOURCES}
        disabled = _load_disabled_sources()
        if source_id not in all_known or source_id in disabled:
            return False
        # Встроенные источники при следующем чтении вернулись бы из DEFAULT_SOURCES —
        # запоминаем их как скрытые, чтобы удаление было постоянным.
        disabled.add(source_id)
        _save_disabled_sources(disabled)
        kept = [s for s in cls.list_sources() if s.get('id') != source_id]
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
    def _existing_youtube_video_ids(cls, out_dir: Path) -> set[str]:
        ids: set[str] = set()
        clean_dir = out_dir / 'clean_txt'
        if clean_dir.exists():
            for p in clean_dir.glob('*.txt'):
                m = re.search(r'_\[([^\]]+)\]_', p.name)
                if m:
                    ids.add(m.group(1))
        try:
            from apps.decision.models import TimelineEvent
            for ext_key in TimelineEvent.objects.filter(
                source_kind='youtube', external_key__startswith='yt:'
            ).values_list('external_key', flat=True):
                ids.add(str(ext_key)[3:])
        except Exception:
            pass
        return ids

    @classmethod
    def sync_youtube_source(
        cls,
        source: dict,
        limit: int = 25,
        days: int = 90,
        mode: str = 'incremental',
        progress_cb=None,
    ) -> str:
        folder = source.get('folder') or f"youtube/{source['id']}"
        out_dir = _memory_root() / folder
        script_path = Path(settings.BASE_DIR) / 'scripts' / 'fetch_youtube_subs.py'
        is_backfill = (mode == 'backfill')
        max_limit = 200 if is_backfill else 25
        eff_limit = max(1, min(int(limit or (150 if is_backfill else 25)), max_limit))
        eff_days = max(1, min(int(days or (730 if is_backfill else 90)), 1825))
        timeout_sec = 900 if is_backfill else 240

        if not is_backfill:
            existing_ids = cls._existing_youtube_video_ids(out_dir)
            if existing_ids:
                archive_file = out_dir / 'downloaded_archive.txt'
                archive_file.parent.mkdir(parents=True, exist_ok=True)
                existing_lines: set[str] = set()
                if archive_file.exists():
                    try:
                        existing_lines = set(archive_file.read_text(encoding='utf-8').splitlines())
                    except Exception:
                        existing_lines = set()
                missing_lines = [f"youtube {vid}" for vid in sorted(existing_ids) if f"youtube {vid}" not in existing_lines]
                if missing_lines:
                    try:
                        with archive_file.open('a', encoding='utf-8') as fh:
                            for ln in missing_lines:
                                fh.write(ln + '\n')
                    except Exception:
                        pass

        cmd = [
            sys.executable,
            str(script_path),
            '--url',
            source['url'],
            '--out',
            str(out_dir),
            '--limit',
            str(eff_limit),
            '--days',
            str(eff_days),
            '--channel',
            str(source.get('name') or ''),
        ]
        if source.get('api_only'):
            cmd.append('--api-only')

        if progress_cb is not None:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding='utf-8',
                errors='replace',
            )
            tail_lines: list[str] = []
            saved_count = 0
            try:
                assert proc.stdout is not None
                for raw_line in proc.stdout:
                    line = raw_line.strip()
                    if line:
                        tail_lines.append(line)
                        if len(tail_lines) > 20:
                            tail_lines.pop(0)
                        if '[YT] saved' in line:
                            saved_count += 1
                        try:
                            progress_cb(line, saved_count)
                        except Exception:
                            pass
                rc = proc.wait(timeout=timeout_sec)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise RuntimeError("Таймаут загрузки субтитров YouTube")
            if rc != 0:
                raise RuntimeError(('\n'.join(tail_lines) or 'Ошибка yt-dlp').strip()[:300])
            return ('\n'.join(tail_lines) or 'OK').strip()[-240:]

        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or 'Ошибка yt-dlp').strip()[:300])
        return (proc.stdout or 'OK').strip()[-240:]

    @classmethod
    def sync_one(cls, source_id: str, limit: int = 15, mode: str = 'incremental', days: int = 90, progress_cb=None) -> dict:
        sources = cls.list_sources()
        src = next((s for s in sources if s.get('id') == source_id), None)
        if not src:
            raise ValueError(f"Источник '{source_id}' не найден.")
        if src['kind'] == 'rss':
            cnt = cls.sync_rss_source(src, limit=limit)
            return {'id': src['id'], 'name': src['name'], 'count': cnt}
        if src['kind'] == 'youtube':
            yt_limit = limit if mode == 'backfill' else min(int(limit or 25), 25)
            msg = cls.sync_youtube_source(src, limit=yt_limit, days=days, mode=mode, progress_cb=progress_cb)
            return {'id': src['id'], 'name': src['name'], 'status': msg}
        raise ValueError(f"Неизвестный тип источника: {src['kind']}")

    @classmethod
    def sync_all(
        cls,
        kinds: tuple[str, ...] = ('rss',),
        limit: int = 15,
        mode: str = 'incremental',
        days: int = 90,
        progress_cb=None,
    ) -> dict:
        sources = cls.list_sources()
        synced = []
        errors = []
        target_sources = [s for s in sources if s.get('kind') in kinds]
        total = len(target_sources)
        for idx, src in enumerate(target_sources, start=1):
            try:
                if src['kind'] == 'rss':
                    cnt = cls.sync_rss_source(src, limit=limit)
                    synced.append({'id': src['id'], 'name': src['name'], 'count': cnt})
                elif src['kind'] == 'youtube':
                    yt_limit = (150 if mode == 'backfill' else 25) if limit == 15 else limit
                    msg = cls.sync_youtube_source(
                        src,
                        limit=yt_limit,
                        days=730 if mode == 'backfill' else days,
                        mode=mode,
                        progress_cb=progress_cb,
                    )
                    synced.append({'id': src['id'], 'name': src['name'], 'status': msg})
                if progress_cb is not None:
                    try:
                        progress_cb(f"synced:{src['id']}", idx, total)
                    except TypeError:
                        pass
            except Exception as exc:
                errors.append(f"{src.get('name')}: {exc}")
        return {'synced': synced, 'errors': errors}
