"""Резервная выгрузка субтитров через youtube-transcript-api.

Используется, когда yt-dlp не может скачать субтитры (например, HTTP 429
на timedtext-URL). Запускается через uvx:

    uvx --from youtube-transcript-api python scripts/fetch_transcripts_api.py \
        --videos-json videos.json --out-json transcripts.json --lang ru

На входе — список видео с id и датой, на выходе — сегменты субтитров.
Очистка и фильтрация текста выполняется основным скриптом fetch_youtube_subs.py.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import requests
from youtube_transcript_api import YouTubeTranscriptApi

# Инстансы Invidious, которые отда captions, когда YouTube блокирует timedtext
INVIDIOUS_INSTANCES = (
    'https://yt.chocolatemoo53.com',
    'https://inv.nadeko.net',
)


def fetch_via_invidious(video_id: str, lang: str) -> str | None:
    """Возвращает VTT-текст субтитров через публичный Invidious API."""
    for base in INVIDIOUS_INSTANCES:
        for attempt in range(3):
            try:
                resp = requests.get(
                    f'{base}/api/v1/captions/{video_id}', timeout=20
                )
                captions = resp.json().get('captions') or []
                caption = next(
                    (c for c in captions if str(c.get('languageCode') or '').lower() == lang.lower()),
                    None,
                )
                if not caption or not caption.get('url'):
                    break
                vtt_resp = requests.get(base + caption['url'], timeout=30)
                text = vtt_resp.text or ''
                if text.startswith('WEBVTT') and len(text) > 200:
                    print(f"[OK] {video_id}: VTT через {base}", flush=True)
                    return text
                break
            except Exception as exc:
                if attempt < 2:
                    time.sleep(2 + attempt * 2)
                    continue
                print(
                    f"[SKIP] Invidious {base}: {str(exc)[:100]}",
                    file=sys.stderr, flush=True,
                )
    return None


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Выгрузка субтитров через youtube-transcript-api."
    )
    parser.add_argument('--videos-json', required=True, help="JSON со списком видео.")
    parser.add_argument('--out-json', required=True, help="Куда записать субтитры.")
    parser.add_argument('--lang', default='ru', help="Язык субтитров (по умолчанию: ru).")
    parser.add_argument('--sleep', type=float, default=1.0, help="Пауза между видео.")
    args = parser.parse_args()

    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    if hasattr(sys.stderr, 'reconfigure'):
        sys.stderr.reconfigure(encoding='utf-8', errors='replace')

    videos = json.loads(Path(args.videos_json).read_text(encoding='utf-8'))
    api = YouTubeTranscriptApi()
    result: dict[str, dict] = {}

    for video in videos:
        video_id = str(video.get('id') or '')
        if not video_id:
            continue
        try:
            transcript = api.fetch(video_id, [args.lang])
            result[video_id] = {
                'lang': transcript.language_code,
                'segments': [seg.text for seg in transcript],
                'vtt': None,
                'error': None,
            }
            print(f"[OK] {video_id}: {len(result[video_id]['segments'])} сегм.", flush=True)
        except Exception as exc:
            vtt = fetch_via_invidious(video_id, args.lang)
            if vtt:
                result[video_id] = {
                    'lang': args.lang, 'segments': [], 'vtt': vtt, 'error': None,
                }
            else:
                result[video_id] = {
                    'lang': None, 'segments': [], 'vtt': None,
                    'error': str(exc)[:200],
                }
                print(f"[SKIP] {video_id}: {str(exc)[:120]}", file=sys.stderr, flush=True)
        time.sleep(max(0.0, args.sleep))

    out_path = Path(args.out_json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8'
    )
    return 0


if __name__ == '__main__':
    sys.exit(main())
