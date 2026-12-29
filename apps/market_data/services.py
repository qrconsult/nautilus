import logging
from dataclasses import dataclass
from decimal import Decimal
from datetime import datetime, timedelta, timezone as dt_timezone
import ccxt
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from apps.exchanges.models import ExchangeAccount, TradingPair
from apps.market_data.models import DerivativesMetric, Candle

logger = logging.getLogger(__name__)

SCHEMA_INGESTION_VERSION = "candle-contract-v1"


def _candle_writer_integration_enabled() -> bool:
    return bool(getattr(settings, "MDF_CANDLE_WRITER_INTEGRATION_ENABLED", False))


def _funding_writer_integration_enabled() -> bool:
    return bool(getattr(settings, "MDF_FUNDING_WRITER_INTEGRATION_ENABLED", False))


def _oi_writer_integration_enabled() -> bool:
    return bool(getattr(settings, "MDF_OI_WRITER_INTEGRATION_ENABLED", False))


def _derivatives_writer_integration_enabled() -> bool:
    return bool(getattr(settings, "MDF_DERIV_WRITER_INTEGRATION_ENABLED", False))


def _require_explicit_utc_times(evaluation_time, collection_timestamp):
    from apps.market_data.funding_contract import is_utc_aware

    if evaluation_time is None or collection_timestamp is None:
        raise ValueError(
            "explicit UTC evaluation_time and collection_timestamp are required "
            "for the funding contract route"
        )
    if not is_utc_aware(evaluation_time) or not is_utc_aware(collection_timestamp):
        raise ValueError(
            "evaluation_time and collection_timestamp must be timezone-aware UTC"
        )
    return evaluation_time, collection_timestamp


def _require_explicit_oi_utc_times(evaluation_time, collection_timestamp):
    from apps.market_data.oi_contract import is_utc_aware

    if evaluation_time is None or collection_timestamp is None:
        raise ValueError(
            "explicit UTC evaluation_time and collection_timestamp are required "
            "for the OI contract route"
        )
    if not is_utc_aware(evaluation_time) or not is_utc_aware(collection_timestamp):
        raise ValueError(
            "evaluation_time and collection_timestamp must be timezone-aware UTC"
        )
    return evaluation_time, collection_timestamp


def _require_explicit_derivatives_utc_times(evaluation_time, collection_timestamp):
    from apps.market_data.derivatives_contract import is_utc_aware

    if evaluation_time is None or collection_timestamp is None:
        raise ValueError(
            "explicit UTC evaluation_time and collection_timestamp are required "
            "for the derivatives contract route"
        )
    if not is_utc_aware(evaluation_time) or not is_utc_aware(collection_timestamp):
        raise ValueError(
            "evaluation_time and collection_timestamp must be timezone-aware UTC"
        )
    return evaluation_time, collection_timestamp


def _contract_timestamps(evaluation_time, collection_timestamp):
    eval_time = evaluation_time if evaluation_time is not None else timezone.now()
    coll_time = collection_timestamp if collection_timestamp is not None else timezone.now()
    return eval_time, coll_time


def _parse_event_timestamp(value):
    """Parse an exchange-provided event time without inventing provenance.

    CCXT/raw exchange numeric timestamps are milliseconds. Naive datetimes and
    unparseable values remain None so the derivatives writer fails closed for
    trusted OK/PARTIAL snapshots instead of substituting the collection clock.
    """
    if value is None or isinstance(value, bool) or value == '':
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            return None
        return value.astimezone(dt_timezone.utc)
    if isinstance(value, (int, float)) or str(value).strip().isdigit():
        try:
            stamp = float(value)
            if stamp <= 0:
                return None
            return datetime.fromtimestamp(stamp / 1000, tz=dt_timezone.utc)
        except (TypeError, ValueError, ArithmeticError, OSError, OverflowError):
            return None
    try:
        from django.utils.dateparse import parse_datetime
        parsed = parse_datetime(str(value))
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed is None or parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(dt_timezone.utc)


EVENT_TIMESTAMP_FIELDS = (
    'event_timestamp', 'timestamp', 'datetime', 'eventTime', 'event_time', 'time', 'T',
)


def _event_timestamp_from_mapping(mapping):
    """Read the first explicitly supplied event-time field, fail-closed."""
    if not isinstance(mapping, dict):
        return None
    for key in EVENT_TIMESTAMP_FIELDS:
        if key in mapping:
            return _parse_event_timestamp(mapping.get(key))
    return None


def _read_error_code(exc: Exception) -> str:
    name = type(exc).__name__.lower()
    if isinstance(exc, TimeoutError) or "timeout" in name:
        return "READ_TIMEOUT"
    if isinstance(exc, (ValueError, TypeError, KeyError, ArithmeticError)) or "parse" in name or "decode" in name:
        return "READ_PARSE_ERROR"
    source_errors = []
    for attr in ("NetworkError", "ExchangeNotAvailable", "ExchangeError"):
        cls = getattr(ccxt, attr, None)
        if isinstance(cls, type):
            source_errors.append(cls)
    if source_errors and isinstance(exc, tuple(source_errors)):
        return "SOURCE_UNAVAILABLE"
    return "READ_ERROR"


@dataclass(frozen=True)
class CandleReadAttempt:
    rows: list
    reason_code: str | None = None
    detail: str | None = None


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
                response_event_time = _parse_event_timestamp((response or {}).get('time'))
                snapshot = {}
                for row in rows:
                    symbol = id_to_symbol.get(str(row.get('symbol') or ''))
                    if not symbol:
                        continue
                    funding_rate = to_decimal(row.get('fundingRate'))
                    next_funding_time = to_datetime_ms(row.get('nextFundingTime'))
                    event_timestamp = _event_timestamp_from_mapping(row)
                    if event_timestamp is None and not any(
                        key in row for key in EVENT_TIMESTAMP_FIELDS
                    ):
                        event_timestamp = response_event_time
                    snapshot[symbol] = {
                        'price': to_decimal(row.get('lastPrice')),
                        'turnover_24h': to_decimal(row.get('turnover24h')),
                        'funding_rate': funding_rate,
                        'open_interest': to_decimal(row.get('openInterest')),
                        'open_interest_usd': to_decimal(row.get('openInterestValue')),
                        'next_funding_time': next_funding_time,
                        'event_timestamp': event_timestamp,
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
                        'event_timestamp': _event_timestamp_from_mapping(ticker),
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
                                   snapshot_row: dict = None, *,
                                   evaluation_time=None, collection_timestamp=None,
                                   event_timestamp=None, evaluation_time_provider=None):
        """
        Универсальный сбор Funding Rate, Open Interest и текущей цены для любой биржи.

        Если передан snapshot_row из fetch_market_snapshot(), сетевые запросы
        по этой паре не выполняются: значения берутся из общего снимка рынка.
        """
        if _derivatives_writer_integration_enabled():
            return self._fetch_and_save_derivatives_contract(
                symbol, account, snapshot_row=snapshot_row,
                evaluation_time=evaluation_time,
                collection_timestamp=collection_timestamp,
                event_timestamp=event_timestamp,
                evaluation_time_provider=evaluation_time_provider,
            )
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

    def _fetch_and_save_derivatives_contract(
        self, symbol: str, account: ExchangeAccount = None,
        snapshot_row: dict = None, *, evaluation_time=None,
        collection_timestamp=None, event_timestamp=None,
        evaluation_time_provider=None,
    ):
        from apps.market_data import derivatives_writer
        from apps.market_data.derivatives_contract import (
            APPROVED_DERIVATIVES_SCHEMA_VERSION,
        )

        if evaluation_time_provider is None:
            _require_explicit_derivatives_utc_times(
                evaluation_time, collection_timestamp,
            )
        else:
            if evaluation_time is not None or not callable(evaluation_time_provider):
                raise ValueError(
                    "evaluation_time_provider must be the only evaluation time source"
                )
            from apps.market_data.derivatives_contract import is_utc_aware
            if collection_timestamp is None or not is_utc_aware(collection_timestamp):
                raise ValueError(
                    "explicit UTC collection_timestamp is required with "
                    "evaluation_time_provider"
                )
        if event_timestamp is None and snapshot_row is not None:
            event_timestamp = _event_timestamp_from_mapping(snapshot_row)

        def _parse_decimal(raw):
            if raw is None or isinstance(raw, bool):
                raise ValueError("invalid decimal")
            value = raw if isinstance(raw, Decimal) else Decimal(str(raw))
            if not value.is_finite():
                raise ValueError("non-finite decimal")
            return value

        base = symbol.split('/')[0]
        pair, _ = TradingPair.objects.get_or_create(
            symbol=symbol,
            exchange=account,
            defaults={
                'base_asset': base,
                'quote_asset': 'USDT',
                'is_active': True,
            },
        )
        derivative = self.is_derivative(symbol)
        source_id = self.exchange_id

        funding_status = 'MISSING'
        oi_status = 'MISSING'
        mark_status = 'MISSING'
        spot_status = 'NOT_APPLICABLE'
        funding_rate = None
        predicted_funding_rate = None
        open_interest = None
        open_interest_usd = None
        mark_price = None
        spot_price = None
        next_funding_time = None

        if derivative:
            if snapshot_row is not None:
                raw_funding = snapshot_row.get('funding_rate')
                if raw_funding is None:
                    funding_status = 'MISSING'
                    funding_rate = None
                else:
                    try:
                        funding_rate = _parse_decimal(raw_funding)
                    except Exception:
                        funding_status = 'ERROR'
                        funding_rate = None
                    else:
                        funding_status = 'OK'
                predicted_funding_rate = None
                next_funding_time = (
                    snapshot_row.get('next_funding_time')
                    if funding_status == 'OK' else None
                )

                if 'price' in snapshot_row:
                    raw_mark = snapshot_row.get('price')
                else:
                    raw_mark = snapshot_row.get('mark_price')
                if raw_mark is None:
                    mark_status = 'MISSING'
                    mark_price = None
                else:
                    try:
                        mark_price = _parse_decimal(raw_mark)
                    except Exception:
                        mark_status = 'ERROR'
                        mark_price = None
                    else:
                        mark_status = 'OK'

                raw_oi = snapshot_row.get('open_interest')
                if raw_oi is None:
                    oi_status = 'MISSING'
                    open_interest = None
                    open_interest_usd = None
                else:
                    try:
                        open_interest = _parse_decimal(raw_oi)
                    except Exception:
                        oi_status = 'ERROR'
                        open_interest = None
                        open_interest_usd = None
                    else:
                        oi_status = 'OK'
                        raw_usd = snapshot_row.get('open_interest_usd')
                        if raw_usd is not None:
                            try:
                                open_interest_usd = _parse_decimal(raw_usd)
                            except Exception:
                                oi_status = 'ERROR'
                                open_interest = None
                                open_interest_usd = None
                        elif mark_status == 'OK' and mark_price is not None:
                            open_interest_usd = open_interest * mark_price
                        else:
                            open_interest_usd = None
            else:
                ex_client = None
                try:
                    ex_client, source_id = self._public_exchange_for(symbol)
                except Exception as exc:
                    logger.debug(
                        "[%s] derivatives public exchange unavailable for %s: %s",
                        self.exchange_id, symbol, exc,
                    )
                if ex_client is None:
                    funding_status = 'ERROR'
                    oi_status = 'ERROR'
                    mark_status = 'ERROR'
                else:
                    funding_info = None
                    try:
                        funding_info = ex_client.fetch_funding_rate(symbol)
                    except Exception as exc:
                        logger.debug(
                            "[%s] Funding rate недоступен для %s: %s",
                            source_id, symbol, exc,
                        )
                        funding_status = 'ERROR'
                        funding_rate = None
                        predicted_funding_rate = None
                        next_funding_time = None
                    else:
                        if not isinstance(funding_info, dict):
                            funding_info = {}
                        if event_timestamp is None:
                            event_timestamp = _event_timestamp_from_mapping(funding_info)
                            if event_timestamp is None:
                                event_timestamp = _event_timestamp_from_mapping(
                                    funding_info.get('info') or {},
                                )
                            if event_timestamp is None:
                                raw_info = funding_info.get('info') or {}
                                event_timestamp = _parse_event_timestamp(
                                    funding_info.get('fundingTimestamp')
                                    or raw_info.get('fundingTime')
                                    or raw_info.get('fundingRateTimestamp')
                                )
                        raw_fr = funding_info.get('fundingRate')
                        if raw_fr is None:
                            funding_status = 'MISSING'
                            funding_rate = None
                        else:
                            try:
                                funding_rate = _parse_decimal(raw_fr)
                            except Exception:
                                funding_status = 'ERROR'
                                funding_rate = None
                            else:
                                funding_status = 'OK'
                        raw_pred = funding_info.get('nextFundingRate')
                        if raw_pred is not None:
                            try:
                                predicted_funding_rate = _parse_decimal(raw_pred)
                            except Exception:
                                funding_status = 'ERROR'
                                funding_rate = None
                                predicted_funding_rate = None
                        else:
                            predicted_funding_rate = None
                        if funding_status == 'OK':
                            try:
                                next_funding_time = self._parse_funding_time(
                                    funding_info,
                                )
                            except Exception:
                                next_funding_time = None
                        else:
                            next_funding_time = None

                        raw_mark = funding_info.get('markPrice')
                        if raw_mark is None:
                            mark_status = 'MISSING'
                            mark_price = None
                        else:
                            try:
                                mark_price = _parse_decimal(raw_mark)
                            except Exception:
                                mark_status = 'ERROR'
                                mark_price = None
                            else:
                                mark_status = 'OK'

                    if mark_status != 'OK':
                        try:
                            ticker = ex_client.fetch_ticker(symbol)
                        except Exception as exc:
                            logger.debug(
                                "[%s] Ошибка получения тикера %s: %s",
                                source_id, symbol, exc,
                            )
                            mark_status = 'ERROR'
                            mark_price = None
                        else:
                            if event_timestamp is None:
                                event_timestamp = _event_timestamp_from_mapping(ticker)
                            raw_last = None
                            if isinstance(ticker, dict):
                                raw_last = ticker.get('last')
                                if raw_last is None:
                                    raw_last = ticker.get('close')
                            if raw_last is None:
                                mark_status = 'MISSING'
                                mark_price = None
                            else:
                                try:
                                    mark_price = _parse_decimal(raw_last)
                                except Exception:
                                    mark_status = 'ERROR'
                                    mark_price = None
                                else:
                                    mark_status = 'OK'

                    try:
                        oi_info = ex_client.fetch_open_interest(symbol)
                    except Exception as exc:
                        logger.debug(
                            "[%s] Open interest недоступен для %s: %s",
                            source_id, symbol, exc,
                        )
                        oi_status = 'ERROR'
                        open_interest = None
                        open_interest_usd = None
                    else:
                        if not isinstance(oi_info, dict):
                            oi_info = {}
                        if event_timestamp is None:
                            event_timestamp = _event_timestamp_from_mapping(oi_info)
                        raw_oi = oi_info.get('openInterestAmount')
                        if raw_oi is None:
                            oi_status = 'MISSING'
                            open_interest = None
                            open_interest_usd = None
                        else:
                            try:
                                open_interest = _parse_decimal(raw_oi)
                            except Exception:
                                oi_status = 'ERROR'
                                open_interest = None
                                open_interest_usd = None
                            else:
                                oi_status = 'OK'
                                raw_usd = oi_info.get('openInterestValue')
                                if raw_usd is not None:
                                    try:
                                        open_interest_usd = _parse_decimal(raw_usd)
                                    except Exception:
                                        oi_status = 'ERROR'
                                        open_interest = None
                                        open_interest_usd = None
                                elif mark_status == 'OK' and mark_price is not None:
                                    open_interest_usd = open_interest * mark_price
                                else:
                                    open_interest_usd = None
        else:
            funding_status = 'NOT_APPLICABLE'
            oi_status = 'NOT_APPLICABLE'
            funding_rate = None
            predicted_funding_rate = None
            open_interest = None
            open_interest_usd = None
            next_funding_time = None
            if snapshot_row is not None:
                if 'price' in snapshot_row:
                    raw_mark = snapshot_row.get('price')
                else:
                    raw_mark = snapshot_row.get('mark_price')
                if raw_mark is None:
                    mark_status = 'MISSING'
                    mark_price = None
                else:
                    try:
                        mark_price = _parse_decimal(raw_mark)
                    except Exception:
                        mark_status = 'ERROR'
                        mark_price = None
                    else:
                        mark_status = 'OK'
            else:
                ex_client = None
                try:
                    ex_client, source_id = self._public_exchange_for(symbol)
                except Exception as exc:
                    logger.debug(
                        "[%s] spot derivatives public exchange unavailable for %s: %s",
                        self.exchange_id, symbol, exc,
                    )
                if ex_client is None:
                    mark_status = 'ERROR'
                    mark_price = None
                else:
                    try:
                        ticker = ex_client.fetch_ticker(symbol)
                    except Exception as exc:
                        logger.debug(
                            "[%s] Ошибка получения тикера %s: %s",
                            source_id, symbol, exc,
                        )
                        mark_status = 'ERROR'
                        mark_price = None
                    else:
                        if event_timestamp is None:
                            event_timestamp = _event_timestamp_from_mapping(ticker)
                        raw_last = None
                        if isinstance(ticker, dict):
                            raw_last = ticker.get('last')
                            if raw_last is None:
                                raw_last = ticker.get('close')
                        if raw_last is None:
                            mark_status = 'MISSING'
                            mark_price = None
                        else:
                            try:
                                mark_price = _parse_decimal(raw_last)
                            except Exception:
                                mark_status = 'ERROR'
                                mark_price = None
                            else:
                                mark_status = 'OK'

        if base.upper() in ('BTC', 'ETH'):
            try:
                raw_spot = self.fetch_spot_price(symbol)
            except Exception as exc:
                logger.debug(
                    "[%s] Spot price недоступен для %s: %s",
                    source_id, symbol, exc,
                )
                spot_status = 'ERROR'
                spot_price = None
            else:
                if raw_spot is None:
                    spot_status = 'MISSING'
                    spot_price = None
                else:
                    try:
                        spot_price = _parse_decimal(raw_spot)
                    except Exception:
                        spot_status = 'ERROR'
                        spot_price = None
                    else:
                        spot_status = 'OK'
        else:
            spot_status = 'NOT_APPLICABLE'
            spot_price = None

        statuses = (funding_status, oi_status, mark_status, spot_status)
        if 'OK' in statuses:
            if 'ERROR' in statuses or 'MISSING' in statuses:
                row_status = 'PARTIAL'
            else:
                row_status = 'OK'
        elif 'ERROR' in statuses:
            row_status = 'ERROR'
        elif 'MISSING' in statuses:
            row_status = 'MISSING'
        else:
            row_status = 'OK'
        if row_status == 'OK':
            reason_code = None
        elif row_status == 'PARTIAL':
            reason_code = 'READ_ERROR' if 'ERROR' in statuses else 'NO_DATA'
        elif row_status == 'ERROR':
            reason_code = 'READ_ERROR'
        else:
            reason_code = 'NO_DATA'

        if evaluation_time_provider is not None:
            # Evaluate only after every exchange read has completed. The same
            # fail-closed UTC validator still rejects missing/naive/future time.
            evaluation_time = evaluation_time_provider()
            _require_explicit_derivatives_utc_times(
                evaluation_time, collection_timestamp,
            )
        outcome = derivatives_writer.write_derivatives_snapshot(
            pair=pair,
            event_timestamp=event_timestamp,
            collection_timestamp=collection_timestamp,
            evaluation_time=evaluation_time,
            funding_status=funding_status,
            oi_status=oi_status,
            mark_status=mark_status,
            spot_status=spot_status,
            funding_rate=funding_rate,
            predicted_funding_rate=predicted_funding_rate,
            open_interest=open_interest,
            open_interest_usd=open_interest_usd,
            mark_price=mark_price,
            spot_price=spot_price,
            next_funding_time=next_funding_time,
            source_exchange=source_id,
            schema_ingestion_version=APPROVED_DERIVATIVES_SCHEMA_VERSION,
            reason_code=reason_code,
            detail=None,
        )
        logger.info(
            "[%s %s] derivatives contract outcome=%s status=%s reason=%s",
            source_id.upper(), symbol, outcome.outcome, outcome.status,
            outcome.reason,
        )
        return outcome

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

    @staticmethod
    def _funding_interval_contract(row: dict):
        """Strict contract interval parser: no default 8, integer 1..24 only."""
        info = row.get('info') or {}
        for candidate in (
            row.get('interval_hours'),
            row.get('interval'),
            info.get('fundingIntervalHour'),
            info.get('fundingRateInterval'),
            info.get('fundingInterval'),
        ):
            if candidate is None:
                continue
            if isinstance(candidate, bool):
                return None
            if isinstance(candidate, int):
                value = candidate
            elif isinstance(candidate, str):
                text = candidate.strip().lower()
                if text.endswith('h'):
                    text = text[:-1].strip()
                if not text.isdigit():
                    return None
                value = int(text)
            else:
                return None
            return value if 1 <= value <= 24 else None
        return None

    @staticmethod
    def _market_funding_interval_hours(market: dict | None) -> int | None:
        """Extract authentic funding interval in whole hours from exchange market metadata.

        Checks `info.fundingIntervalHour` (1..24) first, then Bybit v5
        `info.fundingInterval` in minutes (must be an exact multiple of 60 in 1..24h).
        Never guesses ambiguous values or defaults to 8.
        """
        if not isinstance(market, dict):
            return None
        info = market.get('info')
        if not isinstance(info, dict):
            return None

        raw_hour = info.get('fundingIntervalHour')
        if raw_hour is not None and not isinstance(raw_hour, bool):
            if isinstance(raw_hour, int):
                if 1 <= raw_hour <= 24:
                    return raw_hour
            elif isinstance(raw_hour, str):
                text = raw_hour.strip()
                if text.isdigit():
                    val = int(text)
                    if 1 <= val <= 24:
                        return val

        raw_minutes = info.get('fundingInterval')
        if raw_minutes is not None and not isinstance(raw_minutes, bool):
            if isinstance(raw_minutes, int):
                minutes = raw_minutes
            elif isinstance(raw_minutes, str):
                text = raw_minutes.strip()
                if not text.isdigit():
                    return None
                minutes = int(text)
            else:
                return None
            if minutes >= 60 and minutes % 60 == 0:
                hours = minutes // 60
                if 1 <= hours <= 24:
                    return hours
        return None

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

    def backfill_funding_for_pair(self, pair: TradingPair, days: int = 30, *,
                                  evaluation_time=None, collection_timestamp=None) -> int:
        """Загрузить расчётную историю funding для пары и сохранить её в БД."""
        if _funding_writer_integration_enabled():
            _require_explicit_utc_times(evaluation_time, collection_timestamp)
            if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 3650:
                raise ValueError("days must be an integer between 1 and 3650")
            since = evaluation_time - timedelta(days=days)
            rows = self.fetch_funding_history(pair.symbol, since=since)
            result = self.save_funding_history_contract(
                pair, rows,
                evaluation_time=evaluation_time,
                collection_timestamp=collection_timestamp,
            )
            return result['accepted']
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
            markets = getattr(ex_client, 'markets', None)
            market_interval_hours = (
                self._market_funding_interval_hours(markets.get(symbol))
                if isinstance(markets, dict) else None
            )
            new = 0
            last_ts = None
            for row in batch:
                ts = self._row_timestamp(row)
                if ts is None:
                    continue
                key = int(ts.timestamp() * 1000)
                last_ts = max(last_ts or 0, key)
                if key not in rows:
                    if (
                        isinstance(row, dict)
                        and self._funding_interval_contract(row) is None
                        and market_interval_hours is not None
                    ):
                        rows[key] = {**row, 'interval_hours': market_interval_hours}
                    else:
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

    @staticmethod
    def _valid_saved_pair(pair) -> bool:
        from apps.market_data import candle_writer

        try:
            exchange, reason = candle_writer._validate_pair_identity(pair)
        except Exception:
            return False
        return exchange is not None and reason is None

    def _resolve_contract_pair(self, symbol: str, account: ExchangeAccount = None):
        """Fail-closed pair resolution for contract-enabled writes.

        Never creates or retrieves an exchange-less pair. Returns None without
        mutating pairs when account/pair provenance cannot be validated.
        """
        if account is None:
            return None
        if getattr(account, "pk", None) is None:
            return None
        account_state = getattr(account, "_state", None)
        if account_state is not None and getattr(account_state, "adding", False):
            return None
        if not getattr(account, "exchange_id", None):
            return None
        base = symbol.split('/')[0]
        defaults = {
            'base_asset': base,
            'quote_asset': 'USDT',
            'is_active': True,
        }
        try:
            pair, _ = TradingPair.objects.get_or_create(
                symbol=symbol, exchange=account, defaults=defaults,
            )
        except Exception as exc:
            logger.warning("Contract pair resolution failed for %s: %s", symbol, exc)
            return None
        if not self._valid_saved_pair(pair):
            return None
        return pair

    def _write_candle_row_contract(self, pair, timeframe, row, *, evaluation_time, collection_timestamp):
        from apps.market_data import candle_writer

        return candle_writer.write_candle(
            pair=pair,
            timeframe=timeframe,
            event_timestamp=row['timestamp'],
            collection_timestamp=collection_timestamp,
            open=row['open'],
            high=row['high'],
            low=row['low'],
            close=row['close'],
            volume=row['volume'],
            source_exchange=self.exchange_id,
            schema_ingestion_version=SCHEMA_INGESTION_VERSION,
            evaluation_time=evaluation_time,
        )

    def _save_candles_contract(self, pair, timeframe, rows, *, evaluation_time, collection_timestamp) -> int:
        accepted = 0
        rejected = 0
        for row in rows:
            try:
                outcome = self._write_candle_row_contract(
                    pair, timeframe, row,
                    evaluation_time=evaluation_time,
                    collection_timestamp=collection_timestamp,
                )
            except Exception as exc:
                logger.error("Contract candle write error for %s %s: %s", getattr(pair, 'symbol', pair), timeframe, exc)
                continue
            if outcome.accepted:
                accepted += 1
            elif outcome.rejected:
                rejected += 1
        if rejected:
            logger.info("Contract candle writes rejected: %s %s rejected=%d", getattr(pair, 'symbol', pair), timeframe, rejected)
        return accepted

    def _record_candle_attempt_observation(self, pair, timeframe, attempt, collection_timestamp):
        from apps.market_data import candle_writer

        reason_code = attempt.reason_code or "NO_DATA"
        try:
            return candle_writer.record_candle_observation(
                pair=pair,
                timeframe=timeframe,
                reason_code=reason_code,
                collection_timestamp=collection_timestamp,
                event_timestamp=None,
                source_exchange=self.exchange_id,
                schema_ingestion_version=SCHEMA_INGESTION_VERSION,
                detail=attempt.detail,
            )
        except Exception as exc:
            logger.error("Contract observation error for %s %s: %s", getattr(pair, 'symbol', pair), timeframe, exc)
            return None

    @staticmethod
    def _parse_raw_ohlcv_item(item) -> dict:
        return {
            'timestamp': datetime.fromtimestamp(item[0] / 1000, tz=dt_timezone.utc),
            'open': Decimal(str(item[1])),
            'high': Decimal(str(item[2])),
            'low': Decimal(str(item[3])),
            'close': Decimal(str(item[4])),
            'volume': Decimal(str(item[5])),
        }

    def fetch_ohlcv_rows_attempt(self, symbol: str, timeframe='1h', limit=30) -> CandleReadAttempt:
        """Network-only structured candle read; no database access."""
        try:
            ex_client, _ = self._public_exchange_for(symbol)
            try:
                markets = ex_client.markets or ex_client.load_markets()
            except Exception:
                markets = None
            if markets is not None and not markets.get(symbol):
                logger.warning(
                    f"[{self.exchange_id.upper()} {symbol}] нет в каталоге биржи — свечи не запрашиваем"
                )
                return CandleReadAttempt(rows=[], reason_code="NO_DATA", detail="symbol absent from exchange catalog")
            ohlcv = ex_client.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
            if not ohlcv:
                return CandleReadAttempt(rows=[], reason_code="NO_DATA")
            rows = []
            errors = []
            for item in ohlcv:
                try:
                    rows.append(self._parse_raw_ohlcv_item(item))
                except Exception as exc:
                    errors.append(str(exc))
            if errors:
                detail = f"{len(errors)} malformed row(s): {errors[0]}"
                if rows:
                    return CandleReadAttempt(rows=rows, reason_code="READ_PARSE_ERROR", detail=detail)
                return CandleReadAttempt(rows=[], reason_code="READ_PARSE_ERROR", detail=detail)
            return CandleReadAttempt(rows=rows)
        except Exception as exc:
            logger.error(f"Ошибка загрузки свечей для {symbol}: {exc}")
            return CandleReadAttempt(rows=[], reason_code=_read_error_code(exc), detail=str(exc))

    def _fetch_ohlcv_range_attempt(self, symbol: str, timeframe: str = '1h',
                                   since=None, until=None, limit: int = 1000,
                                   max_pages: int = 200) -> CandleReadAttempt:
        step_ms = self.TIMEFRAME_MS.get(timeframe, 60 * 60 * 1000)
        since_ms = int(since.timestamp() * 1000) if since else None
        until_ms = int(until.timestamp() * 1000) if until else None
        total_limit = limit
        if since_ms is not None and until_ms is not None:
            total_limit = min(100000, max(limit, int((until_ms - since_ms) / step_ms) + 10))
        rows: dict[int, dict] = {}
        cursor = since_ms
        pages = 0
        try:
            ex_client, source_id = self._public_exchange_for(symbol)
        except Exception as exc:
            return CandleReadAttempt(rows=[], reason_code=_read_error_code(exc), detail=str(exc))
        error = None
        parse_errors = []
        while pages < max_pages:
            try:
                batch = ex_client.fetch_ohlcv(
                    symbol, timeframe=timeframe, since=cursor, limit=total_limit,
                    params={'paginate': True},
                )
            except Exception as exc:
                logger.warning(f"[{source_id}] OHLCV history {symbol} стр.{pages}: {exc}")
                error = exc
                break
            pages += 1
            if not batch:
                break
            new = 0
            last_ts = None
            for row in batch:
                try:
                    ts = int(row[0])
                    parsed = self._parse_raw_ohlcv_item(row)
                except Exception as exc:
                    parse_errors.append(str(exc))
                    continue
                last_ts = ts
                if until_ms is not None and ts > until_ms:
                    continue
                if ts not in rows:
                    rows[ts] = parsed
                    new += 1
            if last_ts is None:
                break
            next_cursor = last_ts + step_ms
            if new == 0 or (cursor is not None and next_cursor <= cursor):
                break
            cursor = next_cursor
            if until_ms is not None and cursor > until_ms:
                break
        result_rows = [rows[k] for k in sorted(rows)]
        reason = None
        detail = None
        if error is not None:
            reason = _read_error_code(error)
            detail = str(error)
        if parse_errors:
            parse_detail = f"{len(parse_errors)} malformed row(s): {parse_errors[0]}"
            if reason is None:
                reason = "READ_PARSE_ERROR"
                detail = parse_detail
            else:
                detail = f"{detail}; {parse_detail}"
        if result_rows:
            if reason is not None:
                return CandleReadAttempt(rows=result_rows, reason_code=reason, detail=detail)
            return CandleReadAttempt(rows=result_rows)
        if reason is not None:
            return CandleReadAttempt(rows=[], reason_code=reason, detail=detail)
        return CandleReadAttempt(rows=[], reason_code="NO_DATA")

    def _fetch_and_save_candles_contract(self, symbol, timeframe, limit, account, *,
                                         evaluation_time, collection_timestamp) -> int:
        pair = self._resolve_contract_pair(symbol, account)
        if pair is None:
            logger.warning(
                "[%s %s] contract candle pair resolution failed closed",
                self.exchange_id.upper(), symbol,
            )
            return 0
        attempt = self.fetch_ohlcv_rows_attempt(symbol, timeframe, limit)
        accepted = 0
        if attempt.rows:
            accepted = self._save_candles_contract(
                pair, timeframe, attempt.rows,
                evaluation_time=evaluation_time,
                collection_timestamp=collection_timestamp,
            )
        if (not attempt.rows) or attempt.reason_code is not None:
            self._record_candle_attempt_observation(pair, timeframe, attempt, collection_timestamp)
        return accepted

    def save_candles_attempt(self, pair, timeframe, attempt, *,
                             evaluation_time, collection_timestamp) -> int:
        """Persist a structured contract read attempt through the approved writer."""
        accepted = 0
        if attempt.rows:
            accepted = self._save_candles_contract(
                pair, timeframe, attempt.rows,
                evaluation_time=evaluation_time,
                collection_timestamp=collection_timestamp,
            )
        if (not attempt.rows) or attempt.reason_code is not None:
            self._record_candle_attempt_observation(pair, timeframe, attempt, collection_timestamp)
        return accepted

    def _sync_history_contract(self, symbol, timeframe, days, account, skip_oi, *,
                               evaluation_time, collection_timestamp) -> dict:
        since = evaluation_time - timedelta(days=max(1, int(days)))
        pair = self._resolve_contract_pair(symbol, account)
        if pair is None:
            logger.warning(
                "[%s %s] contract sync pair resolution failed closed",
                self.exchange_id.upper(), symbol,
            )
            return {'symbol': symbol, 'pair_id': None, 'candles': 0, 'funding': 0, 'oi': 0}
        result = {'symbol': symbol, 'pair_id': pair.id, 'candles': 0, 'funding': 0, 'oi': 0}
        attempt = self._fetch_ohlcv_range_attempt(
            symbol, timeframe, since=since, until=evaluation_time,
        )
        if attempt.rows:
            result['candles'] = self._save_candles_contract(
                pair, timeframe, attempt.rows,
                evaluation_time=evaluation_time,
                collection_timestamp=collection_timestamp,
            )
        if (not attempt.rows) or attempt.reason_code is not None:
            self._record_candle_attempt_observation(pair, timeframe, attempt, collection_timestamp)
        funding_rows = self.fetch_funding_history(symbol, since=since)
        result['funding'] = self.save_funding_history(
            pair, funding_rows,
            evaluation_time=evaluation_time,
            collection_timestamp=collection_timestamp,
        )
        if not skip_oi:
            oi_rows = self.fetch_open_interest_history(symbol, timeframe=timeframe, since=since)
            result['oi'] = self.save_open_interest_history(
                pair, oi_rows,
                evaluation_time=evaluation_time,
                collection_timestamp=collection_timestamp,
            )
        logger.info(
            f"[{self.exchange_id.upper()} {symbol}] sync_history: "
            f"candles={result['candles']}, funding={result['funding']}, oi={result['oi']}"
        )
        return result

    def save_funding_history(self, pair: TradingPair, rows: list[dict], *,
                             evaluation_time=None, collection_timestamp=None) -> int:
        if _funding_writer_integration_enabled():
            result = self.save_funding_history_contract(
                pair, rows,
                evaluation_time=evaluation_time,
                collection_timestamp=collection_timestamp,
            )
            return result['accepted']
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

    def save_funding_history_contract(self, pair: TradingPair, rows: list[dict], *,
                                      evaluation_time, collection_timestamp) -> dict:
        from apps.market_data import funding_writer
        from apps.market_data.funding_contract import (
            APPROVED_FUNDING_SCHEMA_VERSION,
            REASON_INVALID_VALUE,
        )

        _require_explicit_utc_times(evaluation_time, collection_timestamp)
        accepted = rejected = duplicates = 0
        reasons = []
        reason_counts = {}
        funding_ids = []
        for row in rows or []:
            if not isinstance(row, dict):
                rejected += 1
                reasons.append(REASON_INVALID_VALUE)
                reason_counts[REASON_INVALID_VALUE] = (
                    reason_counts.get(REASON_INVALID_VALUE, 0) + 1
                )
                continue
            ts = self._row_timestamp(row)
            rate = row.get('fundingRate')
            interval_hours = self._funding_interval_contract(row)
            outcome = funding_writer.write_funding_rate(
                pair=pair,
                event_timestamp=ts,
                collection_timestamp=collection_timestamp,
                evaluation_time=evaluation_time,
                rate=rate,
                interval_hours=interval_hours,
                source_exchange=self.exchange_id,
                schema_ingestion_version=APPROVED_FUNDING_SCHEMA_VERSION,
            )
            if outcome.accepted:
                accepted += 1
                if outcome.funding_id is not None:
                    funding_ids.append(outcome.funding_id)
            else:
                rejected += 1
                first_reason = outcome.reason or funding_writer.REASON_INTEGRITY_ERROR
                reasons.append(first_reason)
                reason_counts[first_reason] = reason_counts.get(first_reason, 0) + 1
                if outcome.reason == funding_writer.REASON_DUPLICATE_FUNDING:
                    duplicates += 1
        return {
            'accepted': accepted,
            'rejected': rejected,
            'duplicates': duplicates,
            'reasons': reasons,
            'reason_counts': reason_counts,
            'funding_ids': funding_ids,
        }

    def save_open_interest_history(self, pair: TradingPair, rows: list[dict], *,
                                   evaluation_time=None, collection_timestamp=None) -> int:
        if _oi_writer_integration_enabled():
            result = self.save_open_interest_history_contract(
                pair, rows,
                evaluation_time=evaluation_time,
                collection_timestamp=collection_timestamp,
            )
            return result['accepted']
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

    def save_open_interest_history_contract(self, pair: TradingPair, rows: list[dict], *,
                                            evaluation_time, collection_timestamp) -> dict:
        from apps.market_data import oi_writer
        from apps.market_data.oi_contract import (
            APPROVED_OI_SCHEMA_VERSION,
            REASON_INVALID_VALUE,
        )

        _require_explicit_oi_utc_times(evaluation_time, collection_timestamp)
        accepted = rejected = duplicates = 0
        reasons = []
        reason_counts = {}
        oi_ids = []
        for row in rows or []:
            if not isinstance(row, dict):
                rejected += 1
                reasons.append(REASON_INVALID_VALUE)
                reason_counts[REASON_INVALID_VALUE] = (
                    reason_counts.get(REASON_INVALID_VALUE, 0) + 1
                )
                continue
            ts = self._row_timestamp(row)
            info = row.get('info') or {}
            oi_value = row.get('openInterestAmount')
            if oi_value is None:
                oi_value = info.get('openInterest')
                if oi_value is None:
                    oi_value = info.get('sumOpenInterest')
            usd_value = row.get('openInterestValue')
            if usd_value is None:
                usd_value = info.get('openInterestValue')
                if usd_value is None:
                    usd_value = info.get('sumOpenInterestValue')
            mark_value = row.get('markPrice')
            outcome = oi_writer.write_oi_history(
                pair=pair,
                event_timestamp=ts,
                collection_timestamp=collection_timestamp,
                evaluation_time=evaluation_time,
                open_interest=oi_value,
                open_interest_usd=usd_value,
                mark_price=mark_value,
                source_exchange=self.exchange_id,
                schema_ingestion_version=APPROVED_OI_SCHEMA_VERSION,
            )
            if outcome.accepted:
                accepted += 1
                if outcome.oi_id is not None:
                    oi_ids.append(outcome.oi_id)
            else:
                rejected += 1
                first_reason = outcome.reason or oi_writer.REASON_INTEGRITY_ERROR
                reasons.append(first_reason)
                reason_counts[first_reason] = reason_counts.get(first_reason, 0) + 1
                if outcome.reason == oi_writer.REASON_DUPLICATE_OI:
                    duplicates += 1
        return {
            'accepted': accepted,
            'rejected': rejected,
            'duplicates': duplicates,
            'reasons': reasons,
            'reason_counts': reason_counts,
            'oi_ids': oi_ids,
        }

    def sync_history(self, symbol: str, timeframe: str = '1h', days: int = 365,
                     account: ExchangeAccount = None, skip_oi: bool = False, *,
                     evaluation_time=None, collection_timestamp=None) -> dict:
        """
        Загружает реальные свечи, funding и OI за период.
        Возвращает счётчики; не бросает исключение на частичных ошибках.
        """
        if _funding_writer_integration_enabled():
            _require_explicit_utc_times(evaluation_time, collection_timestamp)
        if _oi_writer_integration_enabled():
            _require_explicit_oi_utc_times(evaluation_time, collection_timestamp)
        if _candle_writer_integration_enabled():
            eval_time, coll_time = _contract_timestamps(evaluation_time, collection_timestamp)
            try:
                return self._sync_history_contract(
                    symbol, timeframe, days, account, skip_oi,
                    evaluation_time=eval_time,
                    collection_timestamp=coll_time,
                )
            except Exception as exc:
                logger.error("Contract sync_history failed for %s %s: %s", self.exchange_id, symbol, exc)
                return {'symbol': symbol, 'pair_id': None, 'candles': 0, 'funding': 0, 'oi': 0}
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

        funding_since = since
        if _funding_writer_integration_enabled():
            funding_since = evaluation_time - timedelta(days=max(1, int(days)))
        funding_rows = self.fetch_funding_history(symbol, since=funding_since)
        result['funding'] = self.save_funding_history(
            pair, funding_rows,
            evaluation_time=evaluation_time,
            collection_timestamp=collection_timestamp,
        )

        if not skip_oi:
            oi_since = since
            if _oi_writer_integration_enabled():
                oi_since = evaluation_time - timedelta(days=max(1, int(days)))
            oi_rows = self.fetch_open_interest_history(symbol, timeframe=timeframe, since=oi_since)
            result['oi'] = self.save_open_interest_history(
                pair, oi_rows,
                evaluation_time=evaluation_time,
                collection_timestamp=collection_timestamp,
            )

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

    def save_candles(self, pair: TradingPair, timeframe: str, rows: list[dict], *,
                     evaluation_time=None, collection_timestamp=None) -> int:
        """
        Запись свечей в базу. Вызывать только из главного потока: SQLite
        не терпит параллельной записи.
        """
        if _candle_writer_integration_enabled():
            eval_time, coll_time = _contract_timestamps(evaluation_time, collection_timestamp)
            if not rows:
                return 0
            return self._save_candles_contract(
                pair, timeframe, rows,
                evaluation_time=eval_time,
                collection_timestamp=coll_time,
            )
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

    def fetch_and_save_candles(self, symbol: str, timeframe='1h', limit=30, account: ExchangeAccount = None, *,
                               evaluation_time=None, collection_timestamp=None):
        """
        Свечи привязываются к паре строго на указанной бирже (account),
        чтобы не появлялись пары-дубликаты с exchange=None.
        """
        if _candle_writer_integration_enabled():
            eval_time, coll_time = _contract_timestamps(evaluation_time, collection_timestamp)
            try:
                return self._fetch_and_save_candles_contract(
                    symbol, timeframe, limit, account,
                    evaluation_time=eval_time,
                    collection_timestamp=coll_time,
                )
            except Exception as exc:
                logger.error("Contract fetch_and_save_candles failed for %s %s: %s", self.exchange_id, symbol, exc)
                return 0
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
