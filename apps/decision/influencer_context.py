import logging
import re
from collections import Counter
from pathlib import Path

from django.conf import settings

logger = logging.getLogger(__name__)

FILENAME_RE = re.compile(r'^(?P<date>\d{8})_\[(?P<vid>[^\]]+)\]_(?P<title>.+)\.txt$')

BULL_WORDS = (
    'лонг', 'лонги', 'лонговать', 'бычий', 'быки', 'быков', 'пробой вверх',
    'набор позиц', 'покупать', 'покупка', 'буллран', 'альтсезон', 'аккумуляц',
    'перехай', 'бычий флаг', 'золотой крест', 'выход вверх',
)
BEAR_WORDS = (
    'шорт', 'шорты', 'шортить', 'медвежий', 'медведи', 'медведей', 'медвежк',
    'падение', 'падает', 'пролив', 'слив', 'коррекция', 'обвал', 'давление',
    'продавать', 'продажа', 'дамп', 'движение вниз', 'камнем вниз', 'дальше вниз',
    'дистрибуц', 'распределени', 'медвежий флаг', 'медвежий вымпел', 'голова и плечи',
)
NEGATED_BULL_PATTERNS = (
    'не будет рост', 'никаких рост', 'никаких переха', 'не будет переха',
    'без рост', 'не ждать отскок', 'не приходится', 'не торопитесь покупать',
    'не покупа', 'ловушка для бык', 'ложный рост',
)
RISK_TOPICS = {
    'ФРС / ставка': ('фрс', 'пауэлл', 'ставка', 'ставки', 'инфляция', 'cpi', 'fomc'),
    'Геополитика / макро': ('война', 'конфликт', 'санкции', 'нефть', 'тарифы', 'трамп', 'геополитик'),
    'Ликвидации / плечи': ('ликвидац', 'карта ликвидац', 'маржин', 'плеч', 'вынос'),
    'Доминация BTC': ('доминац', 'btc.d'),
}

# Ловим числа вида "92 000", "92000", "$74,500", "92.5к", "92 тысяч"
K_NUMBER_RE = re.compile(r'\b(\d{2,3}(?:[.,]\d)?)\s*(?:к|k|тыс(?:яч)?)\b', re.IGNORECASE)
RAW_NUMBER_RE = re.compile(r'\b(\d{4,6})\b')
COMMA_PRICE_RE = re.compile(r'\$?\b(\d{2,3})[,\s](\d{3})\b')

_ROLE_LABELS = {
    'support': 'Поддержка',
    'resistance': 'Сопротивление',
    'target': 'Цель',
    'mention': 'Уровень',
}


def _classify_level_role(snippet_lower: str) -> str:
    if any(k in snippet_lower for k in ('поддерж', 'дно', 'покуп', 'откуп', 'support', 'buy zone')):
        return 'support'
    if any(k in snippet_lower for k in ('сопротивл', 'отскок', 'продаж', 'resist', 'supply')):
        return 'resistance'
    if any(k in snippet_lower for k in ('цел', 'тейк', 'target', 'рост до', 'падение до')):
        return 'target'
    return 'mention'


def extract_contextual_levels(
    text: str,
    asset: str = 'BTC',
    source: str = '',
    date: str = '',
    limit: int = 5,
) -> list[dict]:
    """Извлекает ценовые уровни с ролью (поддержка/сопротивление/цель), источником и короткой цитатой."""
    clean = ' '.join((text or '').split())
    if not clean:
        return []
    asset_up = str(asset or 'BTC').upper()
    low_bound, high_bound, step = (20000, 250000, 500) if asset_up == 'BTC' else (1000, 8000, 50)
    years = set(range(2020, 2036))

    found: dict[int, dict] = {}

    def _record(raw_val: float, start: int, end: int) -> None:
        val_int = int(round(raw_val))
        if val_int in years:
            return
        if not (low_bound <= val_int <= high_bound):
            return
        rounded = int(round(val_int / float(step)) * step)
        if rounded in found:
            return
        q_start = max(0, start - 55)
        q_end = min(len(clean), end + 55)
        quote = clean[q_start:q_end].strip()
        if q_start > 0:
            quote = '…' + quote
        if q_end < len(clean):
            quote = quote + '…'
        role = _classify_level_role(quote.lower())
        found[rounded] = {
            'price': rounded,
            'role': role,
            'role_label': _ROLE_LABELS[role],
            'source': source or 'RAG',
            'date': date or '',
            'quote': quote,
        }

    for m in COMMA_PRICE_RE.finditer(clean):
        try:
            _record(float(m.group(1) + m.group(2)), m.start(), m.end())
        except ValueError:
            pass
    for m in K_NUMBER_RE.finditer(clean):
        try:
            _record(float(m.group(1).replace(',', '.')) * 1000.0, m.start(), m.end())
        except ValueError:
            pass
    for m in RAW_NUMBER_RE.finditer(clean):
        try:
            _record(float(m.group(1)), m.start(), m.end())
        except ValueError:
            pass

    return list(found.values())[:limit]


def _default_recent_dir() -> Path:
    base = Path(getattr(settings, 'BASE_DIR', Path.cwd()))
    return base / 'data' / 'subtitles' / 'recent_frontman' / 'clean_txt'


def _extract_levels(text: str) -> dict[str, list[int]]:
    """Извлекает наиболее часто упоминаемые ценовые уровни BTC и ETH из текста."""
    btc_counts: Counter[int] = Counter()
    eth_counts: Counter[int] = Counter()

    for m in K_NUMBER_RE.finditer(text):
        try:
            val = float(m.group(1).replace(',', '.')) * 1000.0
        except ValueError:
            continue
        rounded = int(round(val / 500.0) * 500)
        if 25000 <= rounded <= 250000:
            btc_counts[rounded] += 1

    for m in RAW_NUMBER_RE.finditer(text):
        val = int(m.group(1))
        if 25000 <= val <= 250000:
            rounded = int(round(val / 500.0) * 500)
            btc_counts[rounded] += 1
        elif 1000 <= val <= 5500 and val not in (2020, 2021, 2022, 2023, 2024, 2025, 2026, 2027):
            rounded = int(round(val / 50.0) * 50)
            eth_counts[rounded] += 1

    return {
        'BTC': [lvl for lvl, _ in btc_counts.most_common(5)],
        'ETH': [lvl for lvl, _ in eth_counts.most_common(4)],
    }


def _score_text(text_lower: str) -> tuple[int, int, list[str]]:
    bull = sum(text_lower.count(w) for w in BULL_WORDS)
    bear = sum(text_lower.count(w) for w in BEAR_WORDS)
    # Учитываем отрицания бычьих формулировок («никаких перехаёв», «не будет роста» и т.п.)
    neg_bull = sum(text_lower.count(p) for p in NEGATED_BULL_PATTERNS)
    if neg_bull:
        bull = max(0, bull - neg_bull)
        bear += neg_bull * 2
    flags = [
        label for label, keywords in RISK_TOPICS.items()
        if any(k in text_lower for k in keywords)
    ]
    return bull, bear, flags


def _bias_from_scores(bull: int, bear: int) -> tuple[str, str]:
    total = bull + bear
    if total == 0:
        return 'NEUTRAL', 'Нейтральный'
    ratio = (bull - bear) / total
    if ratio >= 0.18:
        return 'BULLISH', 'Бычий уклон'
    if ratio <= -0.18:
        return 'BEARISH', 'Медвежий уклон'
    return 'MIXED', 'Смешанный / осторожный'


class InfluencerContextService:
    """
    Локальный анализатор свежих субтитров @crypto_frontman (без API-ключей).

    Используется как контекстный слой «второй пилот» рядом с техническим сигналом:
    показывает уклон последних выпусков, упомянутые уровни BTC/ETH и макро-риски.
    Не отменяет и не подменяет жёсткие правила стоп-лосса стратегии.
    """

    @classmethod
    def get_multi_source_context(
        cls,
        limit: int = 25,
        watchlist_bases: list[str] | tuple[str, ...] | None = None,
    ) -> dict:
        """
        Динамическая агрегация контекста по ВСЕМ источникам RAG:
        YouTube-каналы (@crypto_frontman, @Pifagortrade, пользовательские),
        RSS-СМИ (CoinDesk, Cointelegraph, ForkLog и др.) и заметки.
        """
        from apps.decision.rag import KnowledgeRAGService

        docs = KnowledgeRAGService.list_documents()
        if not docs:
            return {
                'available': False,
                'channel': 'Все источники',
                'video_count': 0,
                'latest_date': None,
                'bias': 'UNKNOWN',
                'bias_label': 'Нет загруженных источников',
                'bull_score': 0,
                'bear_score': 0,
                'risk_flags': [],
                'key_levels': {'BTC': [], 'ETH': []},
                'ticker_mentions': [],
                'sources_breakdown': [],
                'videos': [],
                'summary_line': 'База знаний пуста. Нажмите «Обновить новости» или «Подтянуть YouTube» в разделе /knowledge/.',
            }

        bases = list(dict.fromkeys(
            [str(b).upper() for b in (watchlist_bases or ('BTC', 'ETH', 'SOL', 'XRP', 'DOGE', 'BNB')) if b]
        ))
        ticker_stats: dict[str, dict] = {
            b: {'symbol': b, 'mentions': 0, 'bull': 0, 'bear': 0} for b in bases
        }
        source_stats: dict[str, dict] = {}
        all_flags: Counter[str] = Counter()
        combined_text_parts: list[str] = []
        items_out: list[dict] = []
        total_bull = 0
        total_bear = 0

        for idx, doc in enumerate(docs[:limit]):
            raw = doc.get('text') or ''
            lower = f"{doc.get('title', '')} {raw}".lower()
            bull, bear, flags = _score_text(lower)
            weight = 3 if idx < 5 else (2 if idx < 12 else 1)
            total_bull += bull * weight
            total_bear += bear * weight
            for f in flags:
                all_flags[f] += 1
            if idx < 10:
                combined_text_parts.append(raw)

            src_name = str(doc.get('source') or 'Источник')
            if src_name not in source_stats:
                source_stats[src_name] = {
                    'name': src_name,
                    'category': doc.get('category', 'influencer'),
                    'doc_count': 0,
                    'bull_score': 0,
                    'bear_score': 0,
                }
            source_stats[src_name]['doc_count'] += 1
            source_stats[src_name]['bull_score'] += bull
            source_stats[src_name]['bear_score'] += bear

            for b in bases:
                b_low = b.lower()
                hit = (
                    (b == 'BTC' and ('btc' in lower or 'биткоин' in lower or 'bitcoin' in lower))
                    or (b == 'ETH' and ('eth' in lower or 'эфир' in lower or 'ethereum' in lower))
                    or (b == 'SOL' and ('sol' in lower or 'солан' in lower or 'solana' in lower))
                    or (b not in ('BTC', 'ETH', 'SOL') and bool(re.search(rf'\b{re.escape(b_low)}\b', lower)))
                )
                if hit:
                    ticker_stats[b]['mentions'] += 1
                    ticker_stats[b]['bull'] += bull
                    ticker_stats[b]['bear'] += bear

            item_bias, item_bias_label = _bias_from_scores(bull, bear)
            items_out.append({
                'date': doc.get('date') or '',
                'source': src_name,
                'category': doc.get('category', ''),
                'url': doc.get('url') or '',
                'title': doc.get('title') or '',
                'bias': item_bias,
                'bias_label': item_bias_label,
                'bull': bull,
                'bear': bear,
                'risk_flags': flags,
                'words': len(raw.split()),
            })

        sources_breakdown = []
        for s in source_stats.values():
            sb, sbl = _bias_from_scores(s['bull_score'], s['bear_score'])
            sources_breakdown.append({**s, 'bias': sb, 'bias_label': sbl})
        sources_breakdown.sort(key=lambda x: x['doc_count'], reverse=True)

        ticker_mentions = []
        for t in ticker_stats.values():
            if t['mentions'] > 0:
                tb, tbl = _bias_from_scores(t['bull'], t['bear'])
                ticker_mentions.append({
                    'symbol': t['symbol'],
                    'mentions': t['mentions'],
                    'bias': tb,
                    'bias_label': tbl,
                })
        ticker_mentions.sort(key=lambda x: x['mentions'], reverse=True)

        bias, bias_label = _bias_from_scores(total_bull, total_bear)
        key_levels = _extract_levels('\n'.join(combined_text_parts))
        contextual_btc: list[dict] = []
        contextual_eth: list[dict] = []
        seen_btc: set[int] = set()
        seen_eth: set[int] = set()
        for doc in docs[:10]:
            d_text = f"{doc.get('title', '')}. {doc.get('text', '')}"
            d_src = str(doc.get('source') or 'RAG')
            d_date = str(doc.get('date') or '')
            for lvl in extract_contextual_levels(d_text, 'BTC', d_src, d_date, limit=3):
                if lvl['price'] not in seen_btc and len(contextual_btc) < 5:
                    seen_btc.add(lvl['price'])
                    contextual_btc.append(lvl)
            for lvl in extract_contextual_levels(d_text, 'ETH', d_src, d_date, limit=3):
                if lvl['price'] not in seen_eth and len(contextual_eth) < 4:
                    seen_eth.add(lvl['price'])
                    contextual_eth.append(lvl)
        contextual_levels = {'BTC': contextual_btc, 'ETH': contextual_eth}
        top_flags = [flag for flag, _ in all_flags.most_common(4)]
        latest_date = next((x['date'] for x in items_out if x['date']), None)
        src_count = len(sources_breakdown)

        parts = [f"Консенсус ({src_count} источн., {len(items_out)} док.): {bias_label}"]
        if key_levels['BTC']:
            btc_str = ', '.join(f"${v:,}" for v in key_levels['BTC'][:3])
            parts.append(f"BTC уровни: {btc_str}")
        if top_flags:
            parts.append(f"Риски: {', '.join(top_flags[:2])}")

        return {
            'available': True,
            'channel': f'Все источники ({src_count})',
            'video_count': len(items_out),
            'latest_date': latest_date,
            'bias': bias,
            'bias_label': bias_label,
            'bull_score': total_bull,
            'bear_score': total_bear,
            'risk_flags': top_flags,
            'key_levels': key_levels,
            'contextual_levels': contextual_levels,
            'ticker_mentions': ticker_mentions,
            'sources_breakdown': sources_breakdown,
            'videos': items_out,
            'summary_line': ' · '.join(parts),
        }

    @classmethod
    def get_recent_context(
        cls,
        limit: int = 10,
        subtitles_dir: Path | str | None = None,
        watchlist_bases: list[str] | tuple[str, ...] | None = None,
    ) -> dict:
        if subtitles_dir is None:
            return cls.get_multi_source_context(
                limit=max(limit, 20),
                watchlist_bases=watchlist_bases,
            )
        folder = Path(subtitles_dir)
        if not folder.exists():
            return {
                'available': False,
                'channel': '@crypto_frontman',
                'video_count': 0,
                'latest_date': None,
                'bias': 'UNKNOWN',
                'bias_label': 'Нет свежих субтитров',
                'bull_score': 0,
                'bear_score': 0,
                'risk_flags': [],
                'key_levels': {'BTC': [], 'ETH': []},
                'videos': [],
                'summary_line': (
                    'Свежие видео ещё не загружены. Запустите: '
                    'uv run python scripts/fetch_youtube_subs.py --preset recent'
                ),
            }

        files = sorted(folder.glob('*.txt'), key=lambda p: p.name, reverse=True)[:limit]
        if not files:
            return {
                'available': False,
                'channel': '@crypto_frontman',
                'video_count': 0,
                'latest_date': None,
                'bias': 'UNKNOWN',
                'bias_label': 'Нет свежих субтитров',
                'bull_score': 0,
                'bear_score': 0,
                'risk_flags': [],
                'key_levels': {'BTC': [], 'ETH': []},
                'videos': [],
                'summary_line': 'Папка recent_frontman пуста.',
            }

        total_bull = 0
        total_bear = 0
        all_flags: Counter[str] = Counter()
        combined_text_parts: list[str] = []
        videos: list[dict] = []

        for idx, path in enumerate(files):
            try:
                raw = path.read_text(encoding='utf-8', errors='replace')
            except Exception as exc:
                logger.warning("Не удалось прочитать субтитры %s: %s", path.name, exc)
                continue

            m = FILENAME_RE.match(path.name)
            if m:
                d_raw = m.group('date')
                vid_date = f"{d_raw[:4]}-{d_raw[4:6]}-{d_raw[6:8]}"
                vid_id = m.group('vid')
                title = m.group('title').strip()
            else:
                vid_date = ''
                vid_id = ''
                title = path.stem

            lower = raw.lower()
            bull, bear, flags = _score_text(lower)
            # Самые свежие ролики весят сильнее (экспоненциальное затухание веса).
            weight = 3 if idx < 3 else (2 if idx < 6 else 1)
            total_bull += bull * weight
            total_bear += bear * weight
            for f in flags:
                all_flags[f] += 1
            if idx < 5:
                combined_text_parts.append(raw)

            vid_bias, vid_bias_label = _bias_from_scores(bull, bear)
            videos.append({
                'date': vid_date,
                'video_id': vid_id,
                'url': f"https://www.youtube.com/watch?v={vid_id}" if vid_id else '',
                'title': title,
                'bias': vid_bias,
                'bias_label': vid_bias_label,
                'bull': bull,
                'bear': bear,
                'risk_flags': flags,
                'words': len(raw.split()),
            })

        bias, bias_label = _bias_from_scores(total_bull, total_bear)
        key_levels = _extract_levels('\n'.join(combined_text_parts))
        top_flags = [flag for flag, _ in all_flags.most_common(4)]
        latest_date = videos[0]['date'] if videos else None

        parts = [f"@crypto_frontman ({len(videos)} свеж., до {latest_date or '—'}): {bias_label}"]
        if key_levels['BTC']:
            btc_str = ', '.join(f"${v:,}" for v in key_levels['BTC'][:3])
            parts.append(f"BTC уровни: {btc_str}")
        if top_flags:
            parts.append(f"Риски: {', '.join(top_flags[:2])}")

        return {
            'available': True,
            'channel': '@crypto_frontman',
            'video_count': len(videos),
            'latest_date': latest_date,
            'bias': bias,
            'bias_label': bias_label,
            'bull_score': total_bull,
            'bear_score': total_bear,
            'risk_flags': top_flags,
            'key_levels': key_levels,
            'videos': videos,
            'summary_line': ' · '.join(parts),
        }
