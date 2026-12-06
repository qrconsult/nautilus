"""External knowledge sources manager: YouTube channels & RSS news feeds."""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import shutil
import socket
import subprocess
import sys
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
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
    def _existing_youtube_video_ids(cls, out_dir: Path, source: dict | None = None) -> set[str]:
        """ID уже скачанных видео.

        Скрипт сохраняет субтитры в подпапку канала (`custom/clean_txt`), поэтому
        поиск идёт рекурсивно: раньше проверялась только `<источник>/clean_txt`,
        из-за чего повторные синхронизации качали уже скачанное заново.
        """
        ids: set[str] = set()
        if out_dir.exists():
            for p in out_dir.rglob('*.txt'):
                if p.name.endswith('.meta.json') or p.name == 'downloaded_archive.txt':
                    continue
                m = re.search(r'_\[([^\]]+)\]_', p.name)
                if m:
                    ids.add(m.group(1))
        try:
            from apps.decision.models import TimelineEvent
            qs = TimelineEvent.objects.filter(
                source_kind='youtube', external_key__startswith='yt:'
            )
            if source:
                # В базе источник может быть записан как id, имя канала или имя папки.
                folder_name = Path(
                    source.get('folder') or f"youtube/{source.get('id')}"
                ).name
                qs = qs.filter(
                    source_id__in={str(source.get('id') or ''), str(source.get('name') or ''), folder_name}
                )
            for ext_key in qs.values_list('external_key', flat=True):
                ids.add(str(ext_key)[3:])
        except Exception:
            pass
        return ids

    @classmethod
    def _youtube_work_dir(cls, out_dir: Path) -> Path:
        """Папка, куда скрипт пишет архив загрузок для источника по URL."""
        return out_dir / 'custom'

    @classmethod
    def _ytdlp_cmd(cls) -> list[str]:
        if shutil.which('yt-dlp'):
            return ['yt-dlp']
        if shutil.which('uvx'):
            return ['uvx', 'yt-dlp']
        return [sys.executable, '-m', 'yt_dlp']

    @classmethod
    def _youtube_source_dir(cls, source: dict) -> Path:
        folder = source.get('folder') or f"youtube/{source['id']}"
        return _memory_root() / folder

    @classmethod
    def _channel_publish_dates(cls, channel_id: str) -> dict[str, str]:
        """Даты публикации последних видео канала из его RSS-ленты."""
        if not channel_id:
            return {}
        url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode('utf-8', 'replace')
        except Exception as exc:
            logger.debug("RSS канала недоступен: %s", exc)
            return {}
        out: dict[str, str] = {}
        for entry in re.findall(r'<entry>.*?</entry>', raw, re.S):
            vid = re.search(r'<yt:videoId>([^<]+)</yt:videoId>', entry)
            pub = re.search(r'<published>([^<]+)</published>', entry)
            if vid and pub:
                out[vid.group(1).strip()] = pub.group(1).strip()[:10]
        return out

    @classmethod
    def _local_video_dates(cls, out_dir: Path) -> dict[str, str]:
        """Даты публикации уже скачанных видео из их `*.meta.json`."""
        out: dict[str, str] = {}
        if not out_dir.exists():
            return out
        for meta_path in out_dir.rglob('*.meta.json'):
            try:
                meta = json.loads(meta_path.read_text(encoding='utf-8'))
            except Exception:
                continue
            vid = str(meta.get('video_id') or '').strip()
            if not vid:
                continue
            iso = str(meta.get('published_at_iso') or '')
            if len(iso) >= 10:
                out[vid] = iso[:10]
                continue
            upload = str(meta.get('upload_date') or '')
            if len(upload) == 8 and upload.isdigit():
                out[vid] = f"{upload[:4]}-{upload[4:6]}-{upload[6:8]}"
        return out

    @classmethod
    def preview_youtube_source(
        cls,
        source_id: str,
        limit: int = 25,
        days: int = 90,
    ) -> dict:
        """Список видео канала без скачивания: что именно будет загружено.

        Возвращает id, название, дату (если отдаёт yt-dlp), длительность и
        признак «уже скачано». Пользователь видит объём до старта загрузки.
        """
        sources = cls.list_sources()
        src = next((s for s in sources if s.get('id') == source_id), None)
        if not src:
            raise ValueError(f"Источник '{source_id}' не найден.")
        if src.get('kind') != 'youtube':
            raise ValueError("Предпросмотр доступен только для YouTube-источников.")

        eff_limit = max(1, min(int(limit or 25), 200))
        eff_days = max(1, min(int(days or 90), 1825))
        date_after = (
            datetime.now(timezone.utc) - timedelta(days=eff_days)
        ).strftime('%Y%m%d')

        cmd = [
            *cls._ytdlp_cmd(),
            '--flat-playlist',
            '--dump-json',
            '--ignore-errors',
            '--playlist-end', str(eff_limit),
            '--dateafter', date_after,
            str(src.get('url') or ''),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding='utf-8',
                errors='replace',
                timeout=120,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("YouTube не ответил за 2 минуты. Повторите позже.")
        except FileNotFoundError:
            raise RuntimeError(
                "Не найден yt-dlp. Установите yt-dlp или uv, чтобы видеть список видео."
            )

        out_dir = cls._youtube_source_dir(src)
        existing = cls._existing_youtube_video_ids(out_dir, src)
        videos: list[dict] = []
        channel_id = ''
        for line in (proc.stdout or '').splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                meta = json.loads(line)
            except (ValueError, TypeError):
                continue
            vid = str(meta.get('id') or '').strip()
            if not vid:
                continue
            if not channel_id:
                channel_id = str(meta.get('playlist_channel_id') or '').strip()
            upload = str(meta.get('upload_date') or '')
            date_str = (
                f"{upload[:4]}-{upload[4:6]}-{upload[6:8]}"
                if len(upload) == 8 and upload.isdigit() else ''
            )
            if not date_str:
                ts = meta.get('timestamp')
                if isinstance(ts, (int, float)):
                    date_str = datetime.fromtimestamp(ts, tz=timezone.utc).strftime('%Y-%m-%d')
            dur = meta.get('duration')
            videos.append({
                'video_id': vid,
                'title': str(meta.get('title') or '').strip(),
                'date': date_str,
                'duration_sec': int(dur) if isinstance(dur, (int, float)) else None,
                'url': f"https://www.youtube.com/watch?v={vid}",
                'downloaded': vid in existing,
            })

        if not videos and (proc.stderr or '').strip():
            err = str(proc.stderr).strip().splitlines()
            raise RuntimeError(f"yt-dlp: {err[-1][:240] if err else 'пустой ответ'}")

        # yt-dlp в режиме списка не отдаёт даты публикации. Берём их из RSS-ленты
        # канала (последние 15 видео) и из уже скачанных метаданных.
        missing_dates = [v for v in videos if not v['date']]
        if missing_dates and channel_id:
            published = cls._channel_publish_dates(channel_id)
            for v in missing_dates:
                v['date'] = published.get(v['video_id'], '')
        still_missing = [v for v in videos if not v['date']]
        if still_missing:
            local_dates = cls._local_video_dates(out_dir)
            for v in still_missing:
                v['date'] = local_dates.get(v['video_id'], '')

        new_count = sum(1 for v in videos if not v['downloaded'])
        return {
            'source': {'id': src['id'], 'name': src['name'], 'url': src.get('url', '')},
            'limit': eff_limit,
            'days': eff_days,
            'videos': videos,
            'total': len(videos),
            'new_count': new_count,
            'existing_count': len(videos) - new_count,
        }

    @classmethod
    def list_youtube_files(cls, source_id: str) -> dict:
        """Локально сохранённые субтитры источника с датами и размером."""
        sources = cls.list_sources()
        src = next((s for s in sources if s.get('id') == source_id), None)
        if not src:
            raise ValueError(f"Источник '{source_id}' не найден.")
        out_dir = cls._youtube_source_dir(src)
        rows: list[dict] = []
        if out_dir.exists():
            for meta_path in out_dir.rglob('*.meta.json'):
                try:
                    meta = json.loads(meta_path.read_text(encoding='utf-8'))
                except Exception:
                    continue
                txt_name = meta_path.name[: -len('.meta.json')] + '.txt'
                txt_path = meta_path.with_name(txt_name)
                vid = str(meta.get('video_id') or '').strip()
                if not vid and not txt_path.exists():
                    continue
                size = txt_path.stat().st_size if txt_path.exists() else 0
                rows.append({
                    'video_id': vid,
                    'title': str(meta.get('title') or '').strip() or txt_name,
                    'date': str(meta.get('published_at_iso') or meta.get('upload_date') or '')[:10],
                    'duration_sec': meta.get('duration_sec'),
                    'size_bytes': size,
                    'url': str(meta.get('url') or ''),
                    'has_text': txt_path.exists(),
                })
        rows.sort(key=lambda r: (r['date'] or '', r['title']), reverse=True)
        total_bytes = sum(r['size_bytes'] for r in rows)
        return {
            'source': {'id': src['id'], 'name': src['name']},
            'files': rows,
            'total': len(rows),
            'total_bytes': total_bytes,
        }

    @classmethod
    def delete_youtube_files(cls, source_id: str, video_ids: list[str]) -> dict:
        """Удаляет файлы субтитров и метаданные выбранных видео.

        События в базе и RAG-индекс не затрагиваются: удаляются только файлы
        субтитров и записи в архиве загрузок, чтобы их можно было скачать заново.
        """
        sources = cls.list_sources()
        src = next((s for s in sources if s.get('id') == source_id), None)
        if not src:
            raise ValueError(f"Источник '{source_id}' не найден.")
        wanted = [str(v).strip() for v in (video_ids or []) if str(v).strip()]
        if not wanted:
            raise ValueError("Не выбрано ни одного видео для удаления.")

        out_dir = cls._youtube_source_dir(src)
        removed_files = 0
        removed_ids: list[str] = []
        missing: list[str] = []
        if out_dir.exists():
            # Имена файлов содержат ID в квадратных скобках. Через glob это не
            # искать: `[...]` там означает класс символов, поэтому фильтруем
            # обычным подстрочным сравнением.
            candidates = [
                p for p in out_dir.rglob('*')
                if p.is_file() and (
                    p.name.endswith('.txt')
                    or p.name.endswith('.meta.json')
                    or p.name.endswith('.vtt')
                    or p.name.endswith('.info.json')
                )
            ]
            for vid in wanted:
                marker = f'_[{vid}]_'
                hits = [p for p in candidates if marker in p.name]
                if not hits:
                    missing.append(vid)
                    continue
                for path in hits:
                    try:
                        path.unlink()
                        removed_files += 1
                    except OSError as exc:
                        logger.warning("Не удалось удалить %s: %s", path, exc)
                removed_ids.append(vid)

        # Чистим архив загрузок, иначе yt-dlp посчитает видео уже скачанным.
        removed_archive = 0
        for archive in out_dir.rglob('downloaded_archive.txt') if out_dir.exists() else []:
            try:
                lines = archive.read_text(encoding='utf-8').splitlines()
            except Exception:
                continue
            keep = [
                ln for ln in lines
                if ln.strip() and ln.split()[-1] not in removed_ids
            ]
            removed_archive += len(lines) - len(keep)
            try:
                archive.write_text('\n'.join(keep) + ('\n' if keep else ''), encoding='utf-8')
            except Exception:
                pass

        return {
            'removed_files': removed_files,
            'removed_videos': len(removed_ids),
            'removed_archive_lines': removed_archive,
            'missing': missing,
        }

    @classmethod
    def sync_youtube_source(
        cls,
        source: dict,
        limit: int = 25,
        days: int = 90,
        mode: str = 'incremental',
        progress_cb=None,
        video_ids: list[str] | None = None,
    ) -> str:
        folder = source.get('folder') or f"youtube/{source['id']}"
        out_dir = _memory_root() / folder
        script_path = Path(settings.BASE_DIR) / 'scripts' / 'fetch_youtube_subs.py'
        is_backfill = (mode == 'backfill')
        picked = [str(v).strip() for v in (video_ids or []) if str(v).strip()]
        if picked:
            # Для выбранных видео не действуют лимит плейлиста и фильтр даты:
            # пользователь уже подтвердил конкретный список.
            eff_limit = len(picked)
            eff_days = 0
        else:
            max_limit = 200 if is_backfill else 25
            eff_limit = max(1, min(int(limit or (150 if is_backfill else 25)), max_limit))
            eff_days = max(1, min(int(days or (730 if is_backfill else 90)), 1825))
        timeout_sec = 900 if is_backfill else 240

        if not is_backfill:
            existing_ids = cls._existing_youtube_video_ids(out_dir, source)
            if existing_ids:
                work_dir = cls._youtube_work_dir(out_dir)
                work_dir.mkdir(parents=True, exist_ok=True)
                archive_file = work_dir / 'downloaded_archive.txt'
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
            '--out',
            str(out_dir),
            '--limit',
            str(eff_limit),
            '--days',
            str(eff_days),
            '--channel',
            str(source.get('name') or ''),
        ]
        if picked:
            # Скачиваем только выбранные пользователем видео, а не весь канал.
            for vid in picked:
                cmd.extend(['--video-id', vid])
        else:
            cmd.extend(['--url', source['url']])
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
            encoding='utf-8',
            errors='replace',
            timeout=timeout_sec,
        )
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or 'Ошибка yt-dlp').strip()[:300])
        return (proc.stdout or 'OK').strip()[-240:]

    @classmethod
    def sync_one(cls, source_id: str, limit: int = 15, mode: str = 'incremental', days: int = 90, progress_cb=None, video_ids: list[str] | None = None) -> dict:
        sources = cls.list_sources()
        src = next((s for s in sources if s.get('id') == source_id), None)
        if not src:
            raise ValueError(f"Источник '{source_id}' не найден.")
        if src['kind'] == 'rss':
            cnt = cls.sync_rss_source(src, limit=limit)
            return {'id': src['id'], 'name': src['name'], 'count': cnt}
        if src['kind'] == 'youtube':
            yt_limit = limit if mode == 'backfill' else min(int(limit or 25), 25)
            msg = cls.sync_youtube_source(
                src, limit=yt_limit, days=days, mode=mode,
                progress_cb=progress_cb, video_ids=video_ids,
            )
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
