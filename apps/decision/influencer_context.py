import copy
import logging
import re
import time
from collections import Counter
from functools import lru_cache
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


_MACRO_SOURCE_HINTS = ('eia ', 'federal reserve', 'oilprice', 'gdelt', 'fomc', 'fred')


def _is_macro_source(src_name: str, category: str) -> bool:
    if str(category or '').lower() == 'geopolitics':
        return True
    low = str(src_name or '').lower()
    return any(h in low for h in _MACRO_SOURCE_HINTS)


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


_COIN_ALIASES: dict[str, tuple[str, ...]] = {
    'BTC': ('btc', 'биткоин', 'биток', 'bitcoin'),
    'ETH': ('eth', 'эфир', 'эфириум', 'ethereum'),
    'SOL': ('sol', 'солан', 'solana'),
    'XRP': ('xrp', 'ripple', 'рипл'),
    'DOGE': ('doge', 'dogecoin', 'доги'),
    'BNB': ('bnb', 'binance coin'),
    'ADA': ('ada', 'cardano', 'кардано'),
    'AVAX': ('avax', 'avalanche'),
    'LINK': ('chainlink',),
    'DOT': ('polkadot',),
    'TON': ('toncoin', 'тонкоин'),
    'LTC': ('ltc', 'litecoin', 'лайткоин'),
    'XMR': ('xmr', 'monero', 'монеро'),
    'BCH': ('bch', 'bitcoin cash'),
    'SUI': ('sui',),
    'TRX': ('trx', 'tron'),
    'AAVE': ('aave',),
    'UNI': ('uniswap',),
    'PEPE': ('pepe',),
    'SHIB': ('shib', 'shiba'),
    'XLM': ('xlm', 'stellar'),
}
_AMBIGUOUS_SHORT_TICKERS = frozenset({'LINK', 'DOT', 'TON', 'NEAR', 'OP', 'UNI', 'VET', 'ARB', 'ATOM', 'ICE', 'GAS', 'ONE'})
_CONTEXT_CACHE: dict[tuple, tuple[float, dict]] = {}
_CONTEXT_CACHE_TTL_SEC = 60.0


_WORD_TOKEN_RE = re.compile(r'[a-zа-яё0-9]+', re.IGNORECASE)


@lru_cache(maxsize=512)
def _ticker_regex(base: str, ambiguous: bool) -> re.Pattern:
    if ambiguous:
        return re.compile(rf'(?:\$|\b){re.escape(base)}\b')
    return re.compile(rf'\b{re.escape(base.lower())}\b')


def _doc_mentions_base(
    base: str,
    raw_text: str,
    lower_text: str,
    raw_tokens: set[str] | None = None,
    lower_tokens: set[str] | None = None,
) -> bool:
    b = base.upper()
    aliases = _COIN_ALIASES.get(b, ())
    if any(alias in lower_text for alias in aliases):
        return True
    if raw_tokens is not None and lower_tokens is not None:
        if b in _AMBIGUOUS_SHORT_TICKERS:
            return b in raw_tokens
        return b.lower() in lower_tokens
    if b in _AMBIGUOUS_SHORT_TICKERS:
        return bool(_ticker_regex(b, True).search(raw_text))
    return bool(_ticker_regex(b, False).search(lower_text))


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
        user=None,
    ) -> dict:
        """
        Динамическая агрегация контекста по ВСЕМ источникам RAG:
        YouTube-каналы (@crypto_frontman, @Pifagortrade, пользовательские),
        RSS-СМИ (CoinDesk, Cointelegraph, ForkLog и др.) и заметки.
        """
        from apps.decision.rag import KnowledgeRAGService, _memory_root

        # Fail-closed cache isolation: non-staff users ALWAYS get per-user
        # cache entries regardless of the legacy rag_per_user setting or
        # whether a SystemGlobalSettings row exists. Only trusted global
        # callers (user=None or staff) share global cache semantics (M-08).
        isolate = KnowledgeRAGService._should_isolate_for_user(user)
        cache_uid = getattr(user, 'id', None) if isolate else None
        # Fail-closed: an isolated caller whose id is None (AnonymousUser or
        # unsaved non-staff User) must NEVER share a cache key — None would
        # collide with the trusted global cache. Bypass the context cache
        # entirely for them (no read, no write) so no cross-user/global
        # cached context can ever be returned (M-08).
        cache_bypass = isolate and cache_uid is None

        mem_root = _memory_root()
        try:
            mem_mtime = max(
                [mem_root.stat().st_mtime]
                + [p.stat().st_mtime for p in mem_root.iterdir() if p.is_dir()]
            )
        except OSError:
            mem_mtime = 0.0

        if watchlist_bases is None:
            try:
                from apps.exchanges.models import TradingPair
                db_bases = list(
                    TradingPair.objects.filter(is_active=True).values_list('base_asset', flat=True)
                )
            except Exception:
                db_bases = []
            raw_bases = db_bases or ['BTC', 'ETH', 'SOL', 'XRP', 'DOGE', 'BNB']
        else:
            raw_bases = list(watchlist_bases)

        bases = list(dict.fromkeys([str(b).upper() for b in raw_bases if b]))
        cache_key = (
            str(mem_root),
            mem_mtime,
            cache_uid,
            int(limit or 25),
            tuple(bases),
        )
        cached = None if cache_bypass else _CONTEXT_CACHE.get(cache_key)
        now_mono = time.monotonic()
        if cached and (now_mono - cached[0]) < _CONTEXT_CACHE_TTL_SEC:
            return copy.deepcopy(cached[1])

        docs = KnowledgeRAGService.list_documents(user=user)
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
        ticker_stats: dict[str, dict] = {
            b: {'symbol': b, 'mentions': 0, 'bull': 0, 'bear': 0} for b in bases
        }
        source_stats: dict[str, dict] = {}
        all_flags: Counter[str] = Counter()
        combined_text_parts: list[str] = []
        items_out: list[dict] = []
        total_bull = 0
        total_bear = 0
        crypto_bull = 0
        crypto_bear = 0

        scan_limit = max(int(limit or 25), 120)
        display_limit = max(int(limit or 25), 30)
        for idx, doc in enumerate(docs[:scan_limit]):
            raw = doc.get('text') or ''
            title_raw = str(doc.get('title') or '')
            combined_raw = f"{title_raw} {raw}"
            lower = combined_raw.lower()
            src_name = str(doc.get('source') or 'Источник')
            cat_name = str(doc.get('category', 'influencer'))
            is_macro = _is_macro_source(src_name, cat_name)
            bull, bear, flags = _score_text(lower)
            weight = 3 if idx < 5 else (2 if idx < 12 else 1)
            total_bull += bull * weight
            total_bear += bear * weight
            if not is_macro:
                crypto_bull += bull * weight
                crypto_bear += bear * weight
            for f in flags:
                all_flags[f] += 1
            if idx < 15 and not is_macro:
                combined_text_parts.append(raw)

            if src_name not in source_stats:
                source_stats[src_name] = {
                    'name': src_name,
                    'category': cat_name,
                    'domain': 'macro' if is_macro else 'crypto',
                    'doc_count': 0,
                    'bull_score': 0,
                    'bear_score': 0,
                }
            source_stats[src_name]['doc_count'] += 1
            source_stats[src_name]['bull_score'] += bull
            source_stats[src_name]['bear_score'] += bear

            raw_tokens = set(_WORD_TOKEN_RE.findall(combined_raw))
            lower_tokens = {w.lower() for w in raw_tokens}
            for b in bases:
                if _doc_mentions_base(b, combined_raw, lower, raw_tokens=raw_tokens, lower_tokens=lower_tokens):
                    ticker_stats[b]['mentions'] += 1
                    ticker_stats[b]['bull'] += bull
                    ticker_stats[b]['bear'] += bear

            if len(items_out) < display_limit:
                item_bias, item_bias_label = _bias_from_scores(bull, bear)
                items_out.append({
                    'date': doc.get('date') or '',
                    'source': src_name,
                    'category': doc.get('category', ''),
                    'url': doc.get('url') or '',
                    'title': title_raw,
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

        crypto_sources = [s for s in sources_breakdown if s.get('domain') != 'macro']
        macro_sources = [s for s in sources_breakdown if s.get('domain') == 'macro']
        if crypto_sources and (crypto_bull or crypto_bear):
            bias, bias_label = _bias_from_scores(crypto_bull, crypto_bear)
        else:
            bias, bias_label = _bias_from_scores(total_bull, total_bear)
        key_levels = _extract_levels('\n'.join(combined_text_parts))
        contextual_btc: list[dict] = []
        contextual_eth: list[dict] = []
        seen_btc: set[int] = set()
        seen_eth: set[int] = set()
        for doc in docs[:15]:
            if _is_macro_source(doc.get('source', ''), doc.get('category', '')):
                continue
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

        total_docs_analyzed = sum(s['doc_count'] for s in sources_breakdown)
        domain_note = (
            f"{len(crypto_sources)} крипто + {len(macro_sources)} макро"
            if macro_sources else f"{src_count} источн."
        )
        parts = [f"Крипто-консенсус ({domain_note}, {total_docs_analyzed} док.): {bias_label}"]
        if contextual_btc:
            btc_str = ', '.join(
                f"${lv['price']:,} ({lv['role_label']}{' · ' + lv['date'] if lv.get('date') else ''})"
                for lv in contextual_btc[:3]
            )
            parts.append(f"BTC уровни из контекста: {btc_str}")
        elif key_levels['BTC']:
            btc_str = ', '.join(f"${v:,}" for v in key_levels['BTC'][:3])
            parts.append(f"BTC уровни: {btc_str}")
        if top_flags:
            parts.append(f"Риски: {', '.join(top_flags[:2])}")

        result = {
            'available': True,
            'channel': f'Все источники ({src_count})',
            'video_count': total_docs_analyzed,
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
        if not cache_bypass:
            if len(_CONTEXT_CACHE) > 32:
                _CONTEXT_CACHE.clear()
            _CONTEXT_CACHE[cache_key] = (now_mono, result)
        return copy.deepcopy(result)

    @classmethod
    def get_recent_context(
        cls,
        limit: int = 10,
        subtitles_dir: Path | str | None = None,
        watchlist_bases: list[str] | tuple[str, ...] | None = None,
        user=None,
    ) -> dict:
        if subtitles_dir is None:
            return cls.get_multi_source_context(
                limit=max(limit, 80),
                watchlist_bases=watchlist_bases,
                user=user,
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
