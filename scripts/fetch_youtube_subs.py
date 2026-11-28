"""Автоматическая выгрузка и очистка субтитров YouTube для разбора стратегий.

Примеры запуска:
  # Обучение Трейдингу + Скальпинг (@crypto_frontman) — чистые стратегии:
  uv run python scripts/fetch_youtube_subs.py --preset education

  # Все видео канала @crypto_frontman за последние 2 года:
  uv run python scripts/fetch_youtube_subs.py --preset all-2y

  # Любой произвольный URL (канал, плейлист или одно видео):
  uv run python scripts/fetch_youtube_subs.py --url "https://www.youtube.com/playlist?list=..." --limit 20
"""

from __future__ import annotations

import argparse
import html
import json
import re
import shutil
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

PRESETS = {
    'education': [
        (
            'education_trading',
            'https://www.youtube.com/playlist?list=PLMQPgjcNHY_4ZXGUbTFU6A3Mkwe121AoF',
        ),
        (
            'scalping',
            'https://www.youtube.com/playlist?list=PLMQPgjcNHY_6PXfGe4EuEjsyqyqyBFqd0',
        ),
    ],
    'trading_bitcoin': [
        (
            'trading_bitcoin',
            'https://www.youtube.com/playlist?list=PLMQPgjcNHY_5-xz-AzaF5yWuQZlspNyFj',
        ),
    ],
    'recent': [
        (
            'recent_frontman',
            'https://www.youtube.com/@crypto_frontman/videos',
        ),
        (
            'recent_pifagortrade',
            'https://www.youtube.com/@Pifagortrade/videos',
        ),
    ],
    'pifagortrade': [
        (
            'recent_pifagortrade',
            'https://www.youtube.com/@Pifagortrade/videos',
        ),
    ],
    'all-2y': [
        (
            'crypto_frontman_2y',
            'https://www.youtube.com/@crypto_frontman/videos',
        ),
    ],
}

TIMESTAMP_LINE_RE = re.compile(
    r'^\d{2}:\d{2}:\d{2}\.\d{3}\s*-->\s*\d{2}:\d{2}:\d{2}\.\d{3}'
)
TAG_RE = re.compile(r'<[^>]+>')
SPACE_RE = re.compile(r'\s+')
LANG_SUFFIX_RE = re.compile(r'\.[a-z]{2}(?:-[A-Za-z]{2})?\.vtt$')
NOISE_LINE_RE = re.compile(r'^(\[[^\]]{0,60}\]|\([^)]{0,60}\))$')
NOISE_PHRASE_RE = re.compile(
    r'(subscribe to (my|the) channel|smash that (like|subscribe)'
    r'|link in the (description|bio)|follow me on (twitter|instagram|telegram))',
    re.IGNORECASE,
)
TRANSCRIPT_API_HELPER = Path(__file__).with_name('fetch_transcripts_api.py')


def find_ytdlp_cmd() -> list[str]:
    if shutil.which('yt-dlp'):
        return ['yt-dlp']
    if shutil.which('uvx'):
        return ['uvx', 'yt-dlp']
    raise RuntimeError(
        "Не найден ни yt-dlp, ни uvx. Установите yt-dlp или uv."
    )


def clean_vtt_to_text(vtt_content: str) -> str:
    """Превращает YouTube .vtt (включая rolling auto-subs) в чистый текст без дублей."""
    lines_out: list[str] = []
    seen_recent: list[str] = []

    for raw in vtt_content.splitlines():
        line = raw.strip()
        if not line:
            continue
        if (
            line.startswith('WEBVTT')
            or line.startswith('Kind:')
            or line.startswith('Language:')
            or line.startswith('NOTE')
            or line.isdigit()
            or TIMESTAMP_LINE_RE.match(line)
        ):
            continue

        line = TAG_RE.sub('', line)
        line = html.unescape(line)
        line = SPACE_RE.sub(' ', line).strip()
        if not line or len(line) < 2:
            continue
        # Рекламные/шумовые реплики не несут смысла для RAG
        if NOISE_LINE_RE.match(line) or NOISE_PHRASE_RE.search(line):
            continue

        # YouTube auto-subs повторяют предыдущую строку в следующем фрейме
        if seen_recent and line == seen_recent[-1]:
            continue
        if seen_recent and line.startswith(seen_recent[-1]):
            # Новая строка расширила предыдущую — заменяем
            lines_out[-1] = line
            seen_recent[-1] = line
            continue
        if line in seen_recent:
            continue

        lines_out.append(line)
        seen_recent.append(line)
        if len(seen_recent) > 4:
            seen_recent.pop(0)

    return '\n'.join(lines_out)


FILENAME_META_RE = re.compile(r'^(?P<date>\d{8})_\[(?P<vid>[^\]]+)\]_(?P<title>.+)$')


def _existing_video_ids(txt_dir: Path) -> set[str]:
    ids: set[str] = set()
    if not txt_dir.exists():
        return ids
    for p in txt_dir.glob('*.txt'):
        m = FILENAME_META_RE.match(p.stem)
        if m:
            ids.add(m.group('vid'))
    return ids


def _write_meta_json(
    txt_path: Path,
    video_id: str,
    title: str,
    upload_date: str,
    channel: str = '',
    url: str = '',
    duration_sec: int | None = None,
) -> Path:
    clean_date = upload_date if (upload_date and len(upload_date) == 8 and upload_date != '00000000' and upload_date.isdigit()) else ''
    published_at_iso = ''
    if clean_date:
        published_at_iso = f"{clean_date[:4]}-{clean_date[4:6]}-{clean_date[6:8]}T00:00:00+00:00"
    meta_payload = {
        'video_id': video_id,
        'channel': channel,
        'url': url or (f"https://www.youtube.com/watch?v={video_id}" if video_id else ''),
        'title': title,
        'upload_date': clean_date,
        'published_at_iso': published_at_iso,
        'duration_sec': duration_sec,
        'fetched_at': datetime.now(timezone.utc).isoformat(),
    }
    meta_path = txt_path.with_suffix('.meta.json')
    meta_path.write_text(json.dumps(meta_payload, ensure_ascii=False, indent=2), encoding='utf-8')
    return meta_path


def convert_folder_vtt_to_txt(raw_dir: Path, txt_dir: Path, channel: str = '') -> list[dict]:
    txt_dir.mkdir(parents=True, exist_ok=True)
    records: list[dict] = []

    for vtt_path in sorted(raw_dir.glob('*.vtt')):
        raw_text = vtt_path.read_text(encoding='utf-8', errors='replace')
        cleaned = clean_vtt_to_text(raw_text)
        # Имя вида: 20250115_[videoId]_Title.ru.vtt -> .txt
        stem = vtt_path.name
        if LANG_SUFFIX_RE.search(stem):
            stem = LANG_SUFFIX_RE.sub('', stem)
        elif stem.endswith('.vtt'):
            stem = stem[: -len('.vtt')]
        txt_path = txt_dir / f'{stem}.txt'
        txt_path.write_text(cleaned, encoding='utf-8')

        m = FILENAME_META_RE.match(stem)
        vid = m.group('vid') if m else ''
        up_date = m.group('date') if m else ''
        title_str = m.group('title') if m else stem
        duration_sec = None
        info_path = raw_dir / f'{stem}.info.json'
        info_channel = channel
        info_url = ''
        if info_path.exists():
            try:
                info = json.loads(info_path.read_text(encoding='utf-8'))
                vid = str(info.get('id') or vid)
                up_date = str(info.get('upload_date') or up_date)
                title_str = str(info.get('title') or title_str)
                info_channel = str(info.get('channel') or info.get('uploader') or info_channel)
                info_url = str(info.get('webpage_url') or info_url)
                if info.get('duration') is not None:
                    duration_sec = int(info['duration'])
            except Exception:
                pass
        _write_meta_json(
            txt_path=txt_path,
            video_id=vid,
            title=title_str,
            upload_date=up_date,
            channel=info_channel,
            url=info_url,
            duration_sec=duration_sec,
        )

        word_count = len(cleaned.split())
        records.append({
            'file': str(txt_path.relative_to(txt_dir.parent)),
            'chars': len(cleaned),
            'words': word_count,
            'video_id': vid,
        })
        print(f"[YT] saved {txt_path.name}", flush=True)

    return records


def download_target(
    base_cmd: list[str],
    urls: list[str],
    target_dir: Path,
    lang: str,
    date_after: str | None,
    limit: int | None,
    sleep_sec: float,
    cookies_from_browser: str | None,
) -> int:
    raw_dir = target_dir / 'raw_vtt'
    raw_dir.mkdir(parents=True, exist_ok=True)
    archive_file = target_dir / 'downloaded_archive.txt'

    cmd = [
        *base_cmd,
        '--ignore-errors',
        '--skip-download',
        '--write-sub',
        '--write-auto-sub',
        '--sub-lang', lang,
        '--sub-format', 'vtt',
        '--sleep-requests', '1',
        '--sleep-subtitles', str(sleep_sec),
        '--download-archive', str(archive_file),
        '--output', str(raw_dir / '%(upload_date)s_[%(id)s]_%(title).90B.%(ext)s'),
    ]
    if date_after:
        cmd.extend(['--dateafter', date_after])
    if limit and limit > 0:
        cmd.extend(['--playlist-end', str(limit)])
    if cookies_from_browser:
        cmd.extend(['--cookies-from-browser', cookies_from_browser])

    cmd.extend(urls)
    print(f"\n>>> Запуск: {' '.join(cmd)}\n", flush=True)
    proc = subprocess.run(cmd, check=False)
    return proc.returncode


def find_uvx_cmd() -> str:
    uvx = shutil.which('uvx')
    if not uvx:
        raise RuntimeError("Не найден uvx. Установите uv для резервной выгрузки субтитров.")
    return uvx


def fetch_via_transcript_api(
    base_cmd: list[str],
    urls: list[str],
    target_dir: Path,
    lang: str,
    date_after: str | None,
    limit: int | None,
    sleep_sec: float,
    channel: str = '',
) -> list[dict]:
    """Резервный путь, когда yt-dlp не смог скачать субтитры (HTTP 429).

    yt-dlp по-прежнему используется для получения списка видео и дат, а сами
    субтитры забираются через youtube-transcript-api и проходят ту же очистку.
    """
    cmd = [
        *base_cmd,
        '--dump-json',
        '--skip-download',
        '--ignore-errors',
        '--playlist-end', str(limit or 20),
        *urls,
    ]
    proc = subprocess.run(
        cmd, capture_output=True, text=True,
        encoding='utf-8', errors='replace', check=False,
    )
    videos: list[dict] = []
    for line in (proc.stdout or '').splitlines():
        try:
            meta = json.loads(line)
        except (ValueError, TypeError):
            continue
        video_id = meta.get('id')
        if not video_id:
            continue
        upload_date = str(meta.get('upload_date') or '')
        if date_after and upload_date and upload_date < date_after:
            continue
        videos.append({
            'id': video_id,
            'date': upload_date or date.today().strftime('%Y%m%d'),
            'title': str(meta.get('title') or video_id),
        })
    if not videos:
        return []

    target_dir.mkdir(parents=True, exist_ok=True)
    videos_path = target_dir / '_videos.json'
    transcripts_path = target_dir / '_transcripts.json'
    videos_path.write_text(
        json.dumps(videos, ensure_ascii=False), encoding='utf-8'
    )

    helper_cmd = [
        find_uvx_cmd(),
        '--from', 'youtube-transcript-api',
        'python', str(TRANSCRIPT_API_HELPER),
        '--videos-json', str(videos_path),
        '--out-json', str(transcripts_path),
        '--lang', lang,
        '--sleep', str(max(0.5, sleep_sec)),
    ]
    print(f"\n>>> Резервная выгрузка субтитров ({lang}): {len(videos)} видео\n", flush=True)
    subprocess.run(helper_cmd, check=False)
    if not transcripts_path.exists():
        return []

    try:
        transcripts = json.loads(transcripts_path.read_text(encoding='utf-8'))
    except (ValueError, OSError):
        return []

    txt_dir = target_dir / 'clean_txt'
    txt_dir.mkdir(parents=True, exist_ok=True)
    existing_ids = _existing_video_ids(txt_dir)
    records: list[dict] = []
    for video in videos:
        if video['id'] in existing_ids:
            continue
        item = transcripts.get(video['id']) or {}
        vtt = item.get('vtt')
        segments = item.get('segments') or []
        if not vtt and not segments:
            continue
        cleaned = clean_vtt_to_text(
            vtt if vtt else '\n'.join(str(s) for s in segments)
        )
        # Короткие реплики бесполезны для поиска — не добавляем в RAG
        if len(cleaned.split()) < 40:
            continue
        safe_title = re.sub(r'[^\w\- ]+', '_', video['title']).strip('_') or video['id']
        out_name = f"{video['date']}_[{video['id']}]_{safe_title[:90]}.txt"
        txt_path = txt_dir / out_name
        txt_path.write_text(cleaned, encoding='utf-8')
        _write_meta_json(
            txt_path=txt_path,
            video_id=video['id'],
            title=video['title'],
            upload_date=video['date'],
            channel=channel or url,
            url=f"https://www.youtube.com/watch?v={video['id']}",
        )
        records.append({
            'file': str(txt_path.relative_to(target_dir)),
            'chars': len(cleaned),
            'words': len(cleaned.split()),
            'video_id': video['id'],
        })
        print(f"[YT] saved {txt_path.name}", flush=True)
    return records


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Выгрузка и очистка субтитров YouTube (без скачивания видео)."
    )
    parser.add_argument(
        '--preset',
        choices=sorted(PRESETS.keys()),
        help="Готовый пресет: education (обучение+скальпинг), trading_bitcoin, all-2y (все за 2 года).",
    )
    parser.add_argument('--url', help="Произвольный URL канала/плейлиста/видео.")
    parser.add_argument(
        '--video-id', action='append', default=[],
        help="ID конкретного видео для загрузки (можно указывать несколько раз).",
    )
    parser.add_argument(
        '--out', default='data/subtitles',
        help="Папка сохранения (по умолчанию: data/subtitles).",
    )
    parser.add_argument('--lang', default='ru', help="Язык субтитров (по умолчанию: ru).")
    parser.add_argument(
        '--days', type=int, default=0,
        help="Фильтр за последние N дней (для all-2y автоматически 730, если не задано).",
    )
    parser.add_argument(
        '--limit', type=int, default=0,
        help="Максимум видео из плейлиста (0 = без лимита).",
    )
    parser.add_argument(
        '--sleep', type=float, default=2.0,
        help="Пауза между запросами субтитров в секундах (защита от HTTP 429).",
    )
    parser.add_argument(
        '--cookies-from-browser', default='',
        help="Если YouTube просит авторизацию/капчу: chrome, edge, firefox.",
    )
    parser.add_argument(
        '--api-only', action='store_true',
        help="Сразу выгружать субтитры через youtube-transcript-api, не пробуя yt-dlp.",
    )
    parser.add_argument(
        '--channel', default='',
        help="Имя канала/источника для метаданных (.meta.json).",
    )
    args = parser.parse_args()

    if not args.preset and not args.url and not args.video_id:
        parser.error("Укажите --preset (например education / all-2y), --url или --video-id.")

    base_cmd = find_ytdlp_cmd()
    out_root = Path(args.out)

    targets: list[tuple[str, list[str]]] = []
    if args.preset:
        targets.extend((name, [url]) for name, url in PRESETS[args.preset])
    if args.video_id:
        targets.append((
            'custom',
            [f"https://www.youtube.com/watch?v={vid}" for vid in args.video_id],
        ))
    elif args.url:
        targets.append(('custom', [args.url]))

    days = args.days
    if days == 0 and args.preset == 'all-2y':
        days = 730
    limit = args.limit
    if limit == 0 and args.preset == 'recent':
        limit = 20
    date_after = (date.today() - timedelta(days=days)).strftime('%Y%m%d') if days > 0 else None

    manifest_path = out_root / 'manifest.json'
    all_manifest: dict[str, list[dict]] = {}
    if manifest_path.exists():
        try:
            all_manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        except Exception:
            all_manifest = {}

    for name, urls in targets:
        target_dir = out_root / name
        records: list[dict] = []
        if not args.api_only:
            download_target(
                base_cmd=base_cmd,
                urls=urls,
                target_dir=target_dir,
                lang=args.lang,
                date_after=date_after,
                limit=limit or None,
                sleep_sec=args.sleep,
                cookies_from_browser=args.cookies_from_browser or None,
            )
            records = convert_folder_vtt_to_txt(
                raw_dir=target_dir / 'raw_vtt',
                txt_dir=target_dir / 'clean_txt',
                channel=args.channel,
            )
        if not records:
            records = fetch_via_transcript_api(
                base_cmd=base_cmd,
                urls=urls,
                target_dir=target_dir,
                lang=args.lang,
                date_after=date_after,
                limit=limit or None,
                sleep_sec=args.sleep,
                channel=args.channel,
            )
        all_manifest[name] = records
        print(
            f"[OK] [{name}] очищено и сохранено текстов: {len(records)} "
            f"в {target_dir / 'clean_txt'}",
            flush=True,
        )

    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(all_manifest, ensure_ascii=False, indent=2),
        encoding='utf-8',
    )
    print(f"\n[INDEX] Индекс сохранён: {manifest_path}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
