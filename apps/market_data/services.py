import logging
from decimal import Decimal
from datetime import datetime, timedelta, timezone as dt_timezone
import ccxt
from django.db import transaction
from django.utils import timezone
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import DerivativesMetric, Candle

logger = logging.getLogger(__name__)


class CryptoCollector:
    """
    Универсальный коннектор для любой из 100+ бирж, поддерживаемых CCXT:
    Bybit, Binance, OKX, Bitget, KuCoin, Gate.io, Kraken, BingX, Hyperliquid, dYdX и др.
    """

    def __init__(self, exchange_id='bybit', account: ExchangeAccount = None,
                 market_type: str = 'swap'):
        self.exchange_id = exchange_id.lower().strip()
        self.account = account
        self.market_type = market_type
        self._markets_cache = None
        self._exchange_class = getattr(ccxt, self.exchange_id, None)
        if not self._exchange_class:
            raise ValueError(f"Биржа '{exchange_id}' не поддерживается библиотекой CCXT.")

        self.exchange = self._build_exchange(market_type)
        self._spot_exchange = None
        self._fallback_exchanges: dict[str, object] = {}

    def _build_exchange(self, market_type: str):
        config = {
            'enableRateLimit': True,
            'options': {
                'defaultType': market_type,
            }
        }

        # Если переданы API-ключи, подключаем аутентификацию
        if self.account and self.account.api_key:
            config['apiKey'] = self.account.api_key
            config['secret'] = self.account.api_secret
            if self.account.api_password:
                config['password'] = self.account.api_password

        exchange = self._exchange_class(config)
        # Sandbox имеет смысл только для приватных ключей. Keyless research-аккаунт
        # должен читать реальную публичную историю mainnet.
        if self.account and self.account.is_testnet and self.account.api_key:
            try:
                exchange.set_sandbox_mode(True)
            except Exception:
                pass
        return exchange

    def _get_spot_exchange(self):
        """Separate CCXT client for spot symbols (BTC/USDT, ETH/USDT)."""
        if self._spot_exchange is None:
            self._spot_exchange = self._build_exchange('spot')
        return self._spot_exchange

    @staticmethod
    def spot_symbol(symbol: str) -> str:
        """BTC/USDT:USDT -> BTC/USDT."""
        parts = str(symbol).split('/')
        if len(parts) < 2:
            return str(symbol)
        quote = parts[1].split(':')[0]
        return f"{parts[0]}/{quote}"

    def fetch_spot_price(self, symbol: str) -> Decimal | None:
        """Public spot price for the carry basis. None if unavailable."""
        try:
            spot = self._get_spot_exchange()
            ticker = spot.fetch_ticker(self.spot_symbol(symbol))
            price = ticker.get('last') or ticker.get('close')
            return Decimal(str(price)) if price else None
        except Exception as e:
            logger.debug(
                f"[{self.exchange_id}] Spot price недоступен для {symbol}: {e}"
            )
            return None

    def fetch_market_snapshot(self) -> dict:
        """
        Один запрос за всем рынком: цена, оборот за 24 часа, фандинг и OI.

        Возвращает словарь «унифицированный символ CCXT -> строка снимка».
        При любой ошибке возвращает пустой словарь: цикл продолжает работать
        прежним путём, по одной паре.

        В поле price идёт lastPrice (последняя сделка), а не markPrice: для
        стопов и трейлинга это ожидаемо, но базис кэрри по нему отличается от
        базиса по markPrice. next_funding_time обязателен — без него funding
        по открытым позициям перестаёт начисляться.
        """
        try:
            ex = self.exchange
            markets = ex.markets or ex.load_markets() or {}
            # У спота и контракта на Bybit один и тот же raw id (BTCUSDT),
            # поэтому контракт должен побеждать независимо от порядка обхода.
            id_to_symbol = {}
            for symbol, market in markets.items():
                raw_id = market.get('id')
                if not raw_id:
                    continue
                is_contract = bool(
                    market.get('contract') or market.get('swap') or market.get('future')
                )
                if raw_id in id_to_symbol and not is_contract:
                    continue
                id_to_symbol[str(raw_id)] = symbol

            def to_decimal(value):
                if value is None or value == '':
                    return None
                try:
                    return Decimal(str(value))
                except (TypeError, ValueError, ArithmeticError):
                    return None

            def to_datetime_ms(value):
                if value is None or value == '':
                    return None
                try:
                    stamp = int(value)
                except (TypeError, ValueError, ArithmeticError):
                    return None
                # 0 и отрицательные — это «время не задано», а не 1970 год:
                # 1970 молча становится ключом расчётного момента в carry.
                if stamp <= 0:
                    return None
                try:
                    return datetime.fromtimestamp(stamp / 1000, tz=dt_timezone.utc)
                except (ArithmeticError, OSError, ValueError):
                    return None

            if hasattr(ex, 'publicGetV5MarketTickers'):
                response = ex.publicGetV5MarketTickers({'category': 'linear'})
                rows = ((response or {}).get('result') or {}).get('list') or []
                snapshot = {}
                for row in rows:
                    symbol = id_to_symbol.get(str(row.get('symbol') or ''))
                    if not symbol:
                        continue
                    funding_rate = to_decimal(row.get('fundingRate'))
                    next_funding_time = to_datetime_ms(row.get('nextFundingTime'))
                    snapshot[symbol] = {
                        'price': to_decimal(row.get('lastPrice')),
                        'turnover_24h': to_decimal(row.get('turnover24h')),
                        'funding_rate': funding_rate,
                        'open_interest': to_decimal(row.get('openInterest')),
                        'open_interest_usd': to_decimal(row.get('openInterestValue')),
                        'next_funding_time': next_funding_time,
                        # Признак считается по факту, а не ставится «на веру»:
                        # в линейных тикерах Bybit у части инструментов (USDC
                        # dated futures) этих полей нет, и безусловное True
                        # вернуло бы тот же молчаливый ноль, что и на чужих
                        # биржах, — только уже на Bybit.
                        'funding_known': (
                            funding_rate is not None and next_funding_time is not None
                        ),
                    }
                return snapshot

            if hasattr(ex, 'fetch_tickers'):
                tickers = ex.fetch_tickers() or {}
                # Общий тикер не отдаёт funding и время расчёта. Ставить здесь
                # ноль нельзя: accrue_funding отфильтрует такую метрику, и
                # funding по открытым позициям молча перестанет начисляться.
                # Признак funding_known отправляет пару на сетевой путь.
                return {
                    symbol: {
                        'price': to_decimal(ticker.get('last') or ticker.get('close')),
                        'turnover_24h': to_decimal(ticker.get('quoteVolume')),
                        'funding_rate': None,
                        'open_interest': None,
                        'open_interest_usd': None,
                        'next_funding_time': None,
                        'funding_known': False,
                    }
                    for symbol, ticker in tickers.items()
                }

            return {}
        except Exception as e:
            logger.warning(f"Снимок рынка недоступен для {self.exchange_id}: {e}")
            return {}

    @classmethod
    def get_all_supported_exchanges(cls) -> list[str]:
        """
        Возвращает полный отсортированный список всех 103+ бирж CCXT.
        """
        return sorted(list(ccxt.exchanges))

    @staticmethod
    def _parse_funding_time(funding_info: dict):
        """
        Извлекает момент СЛЕДУЮЩЕГО funding-расчета из ответа CCXT.

        Биржи отдают его по-разному:
        - OKX: unified nextFundingTimestamp;
        - Bybit/Binance: raw nextFundingTime (unified nextFundingTimestamp = None);
        - Bitget/Gate: только unified fundingTimestamp (ближайший расчёт);
        - некоторые биржи: интервал в interval / fundingIntervalHour.
        """
        raw = funding_info.get('info') or {}

        def to_dt(value):
            if value in (None, ''):
                return None
            try:
                if isinstance(value, (int, float)) or str(value).isdigit():
                    return datetime.fromtimestamp(float(value) / 1000, tz=dt_timezone.utc)
            except (TypeError, ValueError, OSError):
                return None
            try:
                from django.utils.dateparse import parse_datetime
                parsed = parse_datetime(str(value))
                if parsed and parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=dt_timezone.utc)
                return parsed
            except (TypeError, ValueError):
                return None

        # 1. Явный «следующий расчёт»
        direct = (
            funding_info.get('nextFundingTimestamp')
            or raw.get('nextFundingTime')
            or raw.get('nextFundingTimestamp')
            or raw.get('next_funding_time')
        )
        parsed_direct = to_dt(direct)
        if parsed_direct:
            return parsed_direct

        # 2. Ближайший/предыдущий расчёт из unified fundingTimestamp
        base = to_dt(
            funding_info.get('fundingTimestamp')
            or raw.get('fundingTime')
            or raw.get('fundingRateTimestamp')
        )
        if not base:
            return None

        # Интервал: "8h", "4h", "1h" или число часов
        interval_hours = 8
        for candidate in (
            funding_info.get('interval'),
            raw.get('fundingIntervalHour'),
            raw.get('fundingRateInterval'),
            raw.get('fundingInterval'),
        ):
            if not candidate:
                continue
            try:
                interval_hours = int(str(candidate).lower().replace('h', '').strip())
                break
            except (TypeError, ValueError):
                continue
        interval_hours = max(1, interval_hours)

        now = datetime.now(tz=dt_timezone.utc)
        # Если это уже прошедший расчёт — прокручиваем до ближайшего будущего
        while base <= now:
            base += timedelta(hours=interval_hours)
        return base

    def _public_exchange_for(self, symbol: str):
        """Return (ccxt_client, exchange_id) using primary exchange or public swap fallback if unlisted."""
        try:
            if self.get_market(symbol):
                return self.exchange, self.exchange_id
        except Exception:
            return self.exchange, self.exchange_id

        for fallback_id in ('binance', 'okx', 'bitget', 'bybit'):
            if fallback_id == self.exchange_id:
                continue
            ex = self._fallback_exchanges.get(fallback_id)
            if ex is None:
                cls = getattr(ccxt, fallback_id, None)
                if cls is None:
                    continue
                try:
                    ex = cls({'enableRateLimit': True, 'options': {'defaultType': self.market_type}})
                    ex.load_markets()
                except Exception as exc:
                    logger.debug(f"[{self.exchange_id}] Public fallback {fallback_id} init failed: {exc}")
                    continue
                self._fallback_exchanges[fallback_id] = ex
            try:
                markets = ex.markets or ex.load_markets()
                mkt = markets.get(symbol)
                if mkt and mkt.get('active', True):
                    return ex, fallback_id
            except Exception:
                continue
        return self.exchange, self.exchange_id

    def fetch_and_save_derivatives(self, symbol: str, account: ExchangeAccount = None,
                                   snapshot_row: dict = None):
        """
        Универсальный сбор Funding Rate, Open Interest и текущей цены для любой биржи.

        Если передан snapshot_row из fetch_market_snapshot(), сетевые запросы
        по этой паре не выполняются: значения берутся из общего снимка рынка.
        """
        try:
            base = symbol.split('/')[0]
            pair, _ = TradingPair.objects.get_or_create(
                symbol=symbol,
                exchange=account,
                defaults={
                    'base_asset': base,
                    'quote_asset': 'USDT',
                    'is_active': True
                }
            )

            derivative = self.is_derivative(symbol)
            if (
                snapshot_row is not None
                and derivative
                and snapshot_row.get('funding_known') is not True
            ):
                # Снимок без funding (общий тикер любой биржи, кроме Bybit):
                # идём сетевым путём, иначе funding и время расчёта молча
                # останутся нулём и пустотой, и funding не будет начисляться.
                snapshot_row = None

            funding_rate = Decimal('0.0')
            mark_price = Decimal('0.0')
            predicted_funding_rate = None
            next_funding_time = None
            open_interest = Decimal('0.0')
            open_interest_usd = Decimal('0.0')
            # Клиент нужен только для сетевого пути: со снимком рынка
            # ни одного запроса по паре не делается.
            ex_client = None
            source_id = self.exchange_id

            # 0. Готовый снимок рынка: ни одного запроса по этой паре
            if snapshot_row is not None:
                funding_rate = snapshot_row.get('funding_rate') or Decimal('0.0')
                mark_price = snapshot_row.get('price') or Decimal('0.0')
                open_interest = snapshot_row.get('open_interest') or Decimal('0.0')
                open_interest_usd = snapshot_row.get('open_interest_usd') or Decimal('0.0')
                # Без next_funding_time accrue_funding не найдёт ни одного
                # расчётного момента и funding перестанет начисляться.
                next_funding_time = snapshot_row.get('next_funding_time')

            # 1. Запрос Funding Rate (только для деривативов)
            if snapshot_row is None and derivative:
                ex_client, source_id = self._public_exchange_for(symbol)
                try:
                    funding_info = ex_client.fetch_funding_rate(symbol)
                    funding_rate = Decimal(str(funding_info.get('fundingRate') or 0.0))
                    mark_price = Decimal(str(funding_info.get('markPrice') or 0.0))
                    if funding_info.get('nextFundingRate') is not None:
                        predicted_funding_rate = Decimal(str(funding_info['nextFundingRate']))
                    next_funding_time = self._parse_funding_time(funding_info)
                except Exception as fe:
                    logger.debug(f"[{source_id}] Funding rate недоступен для {symbol}: {fe}")

            # 2. Если цена не пришла через Funding, берем из Ticker
            if snapshot_row is None and mark_price == Decimal('0.0'):
                if ex_client is None:
                    ex_client, source_id = self._public_exchange_for(symbol)
                try:
                    ticker = ex_client.fetch_ticker(symbol)
                    mark_price = Decimal(str(ticker.get('last') or ticker.get('close') or 0.0))
                except Exception as te:
                    logger.warning(f"[{source_id}] Ошибка получения тикера {symbol}: {te}")

            # 2b. Spot-цена нужна carry-движку для basis. Запрашиваем только
            # для BTC/ETH, чтобы не удваивать число публичных запросов по всем парам.
            spot_price = None
            if base.upper() in ('BTC', 'ETH'):
                spot_price = self.fetch_spot_price(symbol)

            # 3. Запрос Open Interest (OI) — только для деривативов
            if snapshot_row is None and derivative:
                if ex_client is None:
                    ex_client, source_id = self._public_exchange_for(symbol)
                try:
                    oi_info = ex_client.fetch_open_interest(symbol)
                    open_interest = Decimal(str(oi_info.get('openInterestAmount') or 0.0))
                    open_interest_usd = Decimal(str(oi_info.get('openInterestValue') or (open_interest * mark_price)))
                except Exception as oie:
                    logger.debug(f"[{source_id}] Open interest недоступен для {symbol}: {oie}")

            metric = DerivativesMetric.objects.create(
                pair=pair,
                timestamp=timezone.now(),
                funding_rate=funding_rate,
                predicted_funding_rate=predicted_funding_rate,
                open_interest=open_interest,
                open_interest_usd=open_interest_usd,
                mark_price=mark_price,
                spot_price=spot_price,
                next_funding_time=next_funding_time,
            )

            # Keep settled FundingHistory fresh automatically if missing or >12h stale
            if derivative:
                try:
                    from apps.market_data.models import FundingHistory

                    last_fh = FundingHistory.objects.filter(pair=pair).order_by('-timestamp').first()
                    if last_fh is None or (timezone.now() - last_fh.timestamp).total_seconds() > 12 * 3600:
                        self.backfill_funding_for_pair(pair, days=7)
                except Exception as bfe:
                    logger.debug(f"[{source_id}] Auto funding backfill skipped for {symbol}: {bfe}")

            basis = ''
            if spot_price and spot_price > 0:
                basis = f" | basis {(mark_price / spot_price - 1) * 100:.3f}%"
            if derivative:
                logger.info(
                    f"[{source_id.upper()} {symbol}] Price: {mark_price} | "
                    f"FR: {funding_rate*100:.4f}% | OI: ${open_interest_usd:,.0f}{basis}"
                )
            else:
                logger.info(
                    f"[{source_id.upper()} {symbol}] Price: {mark_price} | spot (без funding/OI){basis}"
                )
            return metric
        except Exception as e:
            logger.error(f"Ошибка запроса деривативов для {symbol} на {self.exchange_id}: {e}")
            raise e

    # ---------- История для research / carry ----------

    TIMEFRAME_MS = {
        '5m': 5 * 60 * 1000,
        '15m': 15 * 60 * 1000,
        '1h': 60 * 60 * 1000,
        '4h': 4 * 60 * 60 * 1000,
        '1d': 24 * 60 * 60 * 1000,
    }

    @staticmethod
    def _row_timestamp(row: dict):
        ts = row.get('timestamp')
        if ts is not None:
            try:
                return datetime.fromtimestamp(float(ts) / 1000, tz=dt_timezone.utc)
            except (TypeError, ValueError, OSError):
                pass
        raw = row.get('datetime') or (row.get('info') or {}).get('fundingTime')
        if raw:
            try:
                return datetime.fromtimestamp(float(raw) / 1000, tz=dt_timezone.utc)
            except (TypeError, ValueError, OSError):
                pass
        return None

    @staticmethod
    def _funding_interval(row: dict) -> int:
        info = row.get('info') or {}
        for candidate in (
            row.get('interval'),
            info.get('fundingIntervalHour'),
            info.get('fundingRateInterval'),
            info.get('fundingInterval'),
        ):
            if candidate is None:
                continue
            try:
                value = int(str(candidate).lower().replace('h', '').strip())
                if 1 <= value <= 24:
                    return value
            except (TypeError, ValueError):
                continue
        return 8

    def fetch_ohlcv_range(self, symbol: str, timeframe: str = '1h',
                          since=None, until=None, limit: int = 1000,
                          max_pages: int = 200) -> list[list]:
        """Пагинированная загрузка свечей вперёд от since до until."""
        step_ms = self.TIMEFRAME_MS.get(timeframe, 60 * 60 * 1000)
        since_ms = int(since.timestamp() * 1000) if since else None
        until_ms = int(until.timestamp() * 1000) if until else None
        total_limit = limit
        if since_ms is not None and until_ms is not None:
            total_limit = min(100000, max(limit, int((until_ms - since_ms) / step_ms) + 10))
        rows: dict[int, list] = {}
        cursor = since_ms
        pages = 0
        ex_client, source_id = self._public_exchange_for(symbol)
        while pages < max_pages:
            try:
                batch = ex_client.fetch_ohlcv(
                    symbol, timeframe=timeframe, since=cursor, limit=total_limit,
                    params={'paginate': True},
                )
            except Exception as e:
                logger.warning(f"[{source_id}] OHLCV history {symbol} стр.{pages}: {e}")
                break
            pages += 1
            if not batch:
                break
            new = 0
            for row in batch:
                ts = int(row[0])
                if until_ms is not None and ts > until_ms:
                    continue
                if ts not in rows:
                    rows[ts] = row
                    new += 1
            last_ts = int(batch[-1][0])
            next_cursor = last_ts + step_ms
            if new == 0 or (cursor is not None and next_cursor <= cursor):
                break
            cursor = next_cursor
            if until_ms is not None and cursor > until_ms:
                break
        return [rows[k] for k in sorted(rows)]

    def backfill_funding_for_pair(self, pair: TradingPair, days: int = 30) -> int:
        """Загрузить расчётную историю funding для пары и сохранить её в БД."""
        since = timezone.now() - timedelta(days=days)
        rows = self.fetch_funding_history(pair.symbol, since=since)
        return self.save_funding_history(pair, rows)

    def fetch_funding_history(self, symbol: str, since=None,
                              limit: int = 1000, max_pages: int = 50) -> list[dict]:
        """История расчётных ставок funding с пагинацией и дедупликацией."""
        rows: dict[int, dict] = {}
        cursor = int(since.timestamp() * 1000) if since else None
        total_limit = limit
        if since is not None:
            # 8h — типичный интервал; с запасом покрываем весь период.
            days = max(1.0, (timezone.now() - since).total_seconds() / 86400.0)
            total_limit = min(20000, max(limit, int(days * 3) + 10))
        pages = 0
        ex_client, source_id = self._public_exchange_for(symbol)
        while pages < max_pages:
            try:
                batch = ex_client.fetch_funding_rate_history(
                    symbol, since=cursor, limit=total_limit,
                    params={'paginate': True},
                )
            except Exception as e:
                logger.warning(f"[{source_id}] funding history {symbol}: {e}")
                if cursor is not None and pages == 0:
                    # Некоторые биржи не принимают since — пробуем без него.
                    try:
                        batch = ex_client.fetch_funding_rate_history(symbol, limit=limit)
                    except Exception as e2:
                        logger.warning(f"[{source_id}] funding history без since: {e2}")
                        break
                else:
                    break
            pages += 1
            if not batch:
                break
            new = 0
            last_ts = None
            for row in batch:
                ts = self._row_timestamp(row)
                if ts is None:
                    continue
                key = int(ts.timestamp() * 1000)
                last_ts = max(last_ts or 0, key)
                if key not in rows:
                    rows[key] = row
                    new += 1
            if new == 0 or last_ts is None:
                break
            next_cursor = last_ts + 1
            if cursor is not None and next_cursor <= cursor:
                break
            cursor = next_cursor
        return [rows[k] for k in sorted(rows)]

    def fetch_open_interest_history(self, symbol: str, timeframe: str = '1h',
                                    since=None, limit: int = 500,
                                    max_pages: int = 50) -> list[dict]:
        """История OI, если биржа её отдаёт. Если нет — пустой список."""
        rows: dict[int, dict] = {}
        cursor = int(since.timestamp() * 1000) if since else None
        step_ms = self.TIMEFRAME_MS.get(timeframe, 60 * 60 * 1000)
        pages = 0
        while pages < max_pages:
            try:
                batch = self.exchange.fetch_open_interest_history(
                    symbol, timeframe=timeframe, since=cursor, limit=limit,
                    params={'paginate': True},
                )
            except Exception as e:
                logger.info(f"[{self.exchange_id}] OI history {symbol} недоступна: {e}")
                break
            pages += 1
            if not batch:
                break
            new = 0
            last_ts = None
            for row in batch:
                ts = self._row_timestamp(row)
                if ts is None:
                    continue
                key = int(ts.timestamp() * 1000)
                last_ts = max(last_ts or 0, key)
                if key not in rows:
                    rows[key] = row
                    new += 1
            if new == 0 or last_ts is None:
                break
            cursor = last_ts + step_ms
        return [rows[k] for k in sorted(rows)]

    def _load_markets(self) -> dict:
        if self._markets_cache is None:
            self._markets_cache = self.exchange.load_markets()
        return self._markets_cache

    def fetch_markets(self, quote: str = 'USDT', market_type: str | None = None,
                      search: str = '', limit: int = 100) -> list[dict]:
        """
        Каталог реально торгуемых инструментов биржи (CCXT load_markets).
        Это источник истины для «чем торговать», а не TradingView.
        """
        markets = self._load_markets()
        query = (search or '').strip().upper()
        rows = []
        for symbol, market in markets.items():
            if not market.get('active', True):
                continue
            if quote and (market.get('quote') or '').upper() != quote.upper():
                continue
            is_swap = bool(market.get('swap'))
            is_spot = bool(market.get('spot'))
            if market_type == 'swap' and not is_swap:
                continue
            if market_type == 'spot' and not is_spot:
                continue
            # By default hide options and dated delivery futures — keep clean PERP + SPOT only.
            if market_type is None and not (is_swap or is_spot):
                continue
            if market_type is None and market.get('option'):
                continue
            base = (market.get('base') or '').upper()
            if query and query not in symbol.upper() and query not in base:
                continue
            limits = market.get('limits') or {}
            amount_min = ((limits.get('amount') or {}).get('min'))
            cost_min = ((limits.get('cost') or {}).get('min'))
            last = market.get('last') or market.get('close')
            min_notional = cost_min
            if not min_notional and amount_min and last:
                try:
                    min_notional = float(amount_min) * float(last)
                except (TypeError, ValueError):
                    min_notional = None
            rows.append({
                'symbol': symbol,
                'exchange': self.exchange_id,
                'base': base,
                'quote': (market.get('quote') or '').upper(),
                'type': market.get('type'),
                'swap': is_swap,
                'spot': is_spot,
                'linear': bool(market.get('linear')),
                'min_notional': round(float(min_notional), 4) if min_notional else None,
                'last': float(last) if last else None,
            })
        rows.sort(key=lambda r: (
            0 if (query and r['base'] == query) else 1,
            0 if r['swap'] else 1,
            r['base'],
            r['symbol'],
        ))
        return rows[:max(1, int(limit))]

    def get_market(self, symbol: str) -> dict | None:
        markets = self._load_markets()
        market = markets.get(symbol)
        if not market or not market.get('active', True):
            return None
        return market

    def is_derivative(self, symbol: str) -> bool:
        """True для контрактов (perp/futures), False для спота.

        Funding Rate и Open Interest существуют только у деривативов.
        Для спотовых пар запрос истории funding гарантированно падает
        ('only support linear and inverse market'), поэтому такие пары
        нельзя гонять через funding-ветки сбора.
        """
        try:
            market = self.get_market(symbol)
        except Exception:
            market = None
        if market:
            if market.get('swap') or market.get('contract') or market.get('future'):
                return True
            if market.get('spot'):
                return False
        # Фолбэк без загрузки каталога: контракты ccxt имеют суффикс расчёта.
        return ':' in symbol

    def ensure_pair(self, symbol: str) -> TradingPair:
        """Создаёт/обновляет TradingPair только если символ есть на бирже."""
        market = self.get_market(symbol)
        if not market:
            raise ValueError(f"Символ {symbol} не найден или неактивен на {self.exchange_id}.")
        limits = market.get('limits') or {}
        cost_min = ((limits.get('cost') or {}).get('min'))
        amount_min = ((limits.get('amount') or {}).get('min'))
        last = market.get('last') or market.get('close')
        min_notional = cost_min
        if not min_notional and amount_min and last:
            try:
                min_notional = Decimal(str(float(amount_min) * float(last)))
            except (TypeError, ValueError):
                min_notional = None
        defaults = {
            'base_asset': market.get('base') or symbol.split('/')[0],
            'quote_asset': market.get('quote') or 'USDT',
            'is_active': True,
        }
        if min_notional:
            defaults['min_notional'] = Decimal(str(min_notional))
        pair, _ = TradingPair.objects.get_or_create(
            symbol=symbol, exchange=self.account, defaults=defaults,
        )
        changed = []
        for field in ('base_asset', 'quote_asset'):
            value = defaults[field]
            if value and getattr(pair, field) != value:
                setattr(pair, field, value)
                changed.append(field)
        if min_notional and pair.min_notional != Decimal(str(min_notional)):
            pair.min_notional = Decimal(str(min_notional))
            changed.append('min_notional')
        if changed:
            pair.save(update_fields=changed)
        return pair

    @staticmethod
    def _resolve_pair(symbol: str, account: ExchangeAccount = None) -> TradingPair:
        base = symbol.split('/')[0]
        if account is not None:
            pair, _ = TradingPair.objects.get_or_create(
                symbol=symbol, exchange=account,
                defaults={'base_asset': base, 'quote_asset': 'USDT', 'is_active': True},
            )
            return pair
        pair, _ = TradingPair.objects.get_or_create(
            symbol=symbol, exchange=None,
            defaults={'base_asset': base, 'quote_asset': 'USDT', 'is_active': True},
        )
        return pair

    def save_funding_history(self, pair: TradingPair, rows: list[dict]) -> int:
        from apps.market_data.models import FundingHistory

        objects = []
        seen = set()
        for row in rows:
            ts = self._row_timestamp(row)
            rate = row.get('fundingRate')
            if ts is None or rate is None or ts in seen:
                continue
            seen.add(ts)
            objects.append(FundingHistory(
                pair=pair, timestamp=ts, rate=Decimal(str(rate)),
                interval_hours=self._funding_interval(row), source=self.exchange_id,
            ))
        if not objects:
            return 0
        FundingHistory.objects.bulk_create(objects, ignore_conflicts=True, batch_size=500)
        return len(objects)

    def save_open_interest_history(self, pair: TradingPair, rows: list[dict]) -> int:
        from apps.market_data.models import OpenInterestHistory

        objects = []
        seen = set()
        for row in rows:
            ts = self._row_timestamp(row)
            if ts is None or ts in seen:
                continue
            seen.add(ts)
            oi = row.get('openInterestAmount')
            if oi is None:
                oi = (row.get('info') or {}).get('openInterest') or (row.get('info') or {}).get('sumOpenInterest')
            value = row.get('openInterestValue')
            if value is None:
                value = (row.get('info') or {}).get('openInterestValue') or (row.get('info') or {}).get('sumOpenInterestValue')
            objects.append(OpenInterestHistory(
                pair=pair, timestamp=ts,
                open_interest=Decimal(str(oi or 0)),
                open_interest_usd=Decimal(str(value)) if value is not None else None,
                mark_price=Decimal(str(row['markPrice'])) if row.get('markPrice') else None,
                source=self.exchange_id,
            ))
        if not objects:
            return 0
        OpenInterestHistory.objects.bulk_create(objects, ignore_conflicts=True, batch_size=500)
        return len(objects)

    def sync_history(self, symbol: str, timeframe: str = '1h', days: int = 365,
                     account: ExchangeAccount = None, skip_oi: bool = False) -> dict:
        """
        Загружает реальные свечи, funding и OI за период.
        Возвращает счётчики; не бросает исключение на частичных ошибках.
        """
        now = timezone.now()
        since = now - timedelta(days=max(1, int(days)))
        pair = self._resolve_pair(symbol, account)
        result = {'symbol': symbol, 'pair_id': pair.id, 'candles': 0, 'funding': 0, 'oi': 0}

        candle_rows = self.fetch_ohlcv_range(symbol, timeframe, since=since, until=now)
        if candle_rows:
            candles = []
            cutoff = now - timedelta(milliseconds=self.TIMEFRAME_MS[timeframe]) if timeframe in ('5m', '15m') else now
            for row in candle_rows:
                ts = datetime.fromtimestamp(row[0] / 1000, tz=dt_timezone.utc)
                if ts > cutoff:
                    continue
                candles.append(Candle(
                    pair=pair, timeframe=timeframe, timestamp=ts,
                    open=Decimal(str(row[1])), high=Decimal(str(row[2])),
                    low=Decimal(str(row[3])), close=Decimal(str(row[4])),
                    volume=Decimal(str(row[5])),
                ))
            try:
                Candle.objects.bulk_create(
                    candles, update_conflicts=True,
                    unique_fields=['pair', 'timeframe', 'timestamp'],
                    update_fields=['open', 'high', 'low', 'close', 'volume'],
                    batch_size=500,
                )
            except Exception:
                for candle in candles:
                    Candle.objects.update_or_create(
                        pair=candle.pair, timeframe=candle.timeframe, timestamp=candle.timestamp,
                        defaults={
                            'open': candle.open, 'high': candle.high, 'low': candle.low,
                            'close': candle.close, 'volume': candle.volume,
                        },
                    )
            result['candles'] = len(candles)

        funding_rows = self.fetch_funding_history(symbol, since=since)
        result['funding'] = self.save_funding_history(pair, funding_rows)

        if not skip_oi:
            oi_rows = self.fetch_open_interest_history(symbol, timeframe=timeframe, since=since)
            result['oi'] = self.save_open_interest_history(pair, oi_rows)

        logger.info(
            f"[{self.exchange_id.upper()} {symbol}] sync_history: "
            f"candles={result['candles']}, funding={result['funding']}, oi={result['oi']}"
        )
        return result

    def fetch_ohlcv_rows(self, symbol: str, timeframe='1h', limit=30) -> list[dict]:
        """
        Только сетевой запрос свечей. В базу ничего не пишет, поэтому
        безопасен для вызова из рабочих потоков.
        """
        try:
            ex_client, _ = self._public_exchange_for(symbol)
            try:
                markets = ex_client.markets or ex_client.load_markets()
            except Exception:
                markets = None  # каталог недоступен — не мешаем сбору
            if markets is not None and not markets.get(symbol):
                # Пара-призрак (есть в базе, но на бирже не торгуется): раньше
                # каждый цикл делал запрос свечей и писал трассировку.
                logger.warning(
                    f"[{self.exchange_id.upper()} {symbol}] нет в каталоге биржи — свечи не запрашиваем"
                )
                return []
            ohlcv = ex_client.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
            rows = []
            for item in ohlcv:
                rows.append({
                    'timestamp': datetime.fromtimestamp(item[0] / 1000, tz=dt_timezone.utc),
                    'open': Decimal(str(item[1])),
                    'high': Decimal(str(item[2])),
                    'low': Decimal(str(item[3])),
                    'close': Decimal(str(item[4])),
                    'volume': Decimal(str(item[5])),
                })
            return rows
        except Exception as e:
            logger.error(f"Ошибка загрузки свечей для {symbol}: {e}")
            return []

    def save_candles(self, pair: TradingPair, timeframe: str, rows: list[dict]) -> int:
        """
        Запись свечей в базу. Вызывать только из главного потока: SQLite
        не терпит параллельной записи.
        """
        if not rows:
            return 0
        # Одна свеча на таймстемп: биржа может отдать дубль в одной пачке.
        deduped = {row['timestamp']: row for row in rows}
        try:
            existing = {
                c.timestamp: c
                for c in Candle.objects.filter(
                    pair=pair, timeframe=timeframe, timestamp__in=list(deduped),
                )
            }
            to_create = []
            to_update = []
            for ts, row in deduped.items():
                values = {
                    'open': row['open'],
                    'high': row['high'],
                    'low': row['low'],
                    'close': row['close'],
                    'volume': row['volume'],
                }
                candle = existing.get(ts)
                if candle is None:
                    to_create.append(Candle(
                        pair=pair, timeframe=timeframe, timestamp=ts, **values,
                    ))
                    continue
                if any(getattr(candle, field) != value for field, value in values.items()):
                    for field, value in values.items():
                        setattr(candle, field, value)
                    to_update.append(candle)
            # Одна транзакция на всю пачку вместо 300 отдельных update_or_create:
            # каждая отдельная запись держала блокировку SQLite и провоцировала
            # 'database is locked' у параллельного сбора.
            with transaction.atomic():
                if to_create:
                    Candle.objects.bulk_create(to_create, batch_size=500, ignore_conflicts=True)
                if to_update:
                    Candle.objects.bulk_update(
                        to_update,
                        ['open', 'high', 'low', 'close', 'volume'],
                        batch_size=500,
                    )
            return len(to_create) + len(to_update)
        except Exception as e:
            logger.error(f"Ошибка записи свечей для {pair.symbol}: {e}")
            return 0

    def fetch_and_save_candles(self, symbol: str, timeframe='1h', limit=30, account: ExchangeAccount = None):
        """
        Свечи привязываются к паре строго на указанной бирже (account),
        чтобы не появлялись пары-дубликаты с exchange=None.
        """
        try:
            rows = self.fetch_ohlcv_rows(symbol, timeframe, limit)
            if not rows:
                return 0
            base = symbol.split('/')[0]
            defaults = {
                'base_asset': base,
                'quote_asset': 'USDT',
                'is_active': True,
            }
            if account is not None:
                pair, _ = TradingPair.objects.get_or_create(symbol=symbol, exchange=account, defaults=defaults)
            else:
                pair, _ = TradingPair.objects.get_or_create(symbol=symbol, defaults=defaults)
            return self.save_candles(pair, timeframe, rows)
        except Exception as e:
            logger.error(f"Ошибка сбора свечей для {symbol}: {e}")
            return 0
