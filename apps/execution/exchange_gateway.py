import logging
import os
from decimal import Decimal, InvalidOperation

import ccxt

logger = logging.getLogger(__name__)


class ExchangeGatewayError(Exception):
    """Ошибка биржевого слоя (сеть, ключи, отклоненный ордер)."""


def real_trading_allowed() -> bool:
    """
    Дополнительный предохранитель: торговля реальными деньгами (не testnet)
    требует явного подтверждения LIVE_TRADING_CONFIRM=YES в окружении.
    Testnet/Demo этим флагом не ограничивается.
    """
    return os.getenv('LIVE_TRADING_CONFIRM', '').strip().upper() == 'YES'


class ExchangeGateway:
    """
    Тонкий синхронный шлюз CCXT для исполнения ордеров (LIVE / Testnet).

    Ключи берутся из ExchangeAccount (в БД хранятся зашифрованными).
    Приватный слой вызывается только после Pre-Trade Risk Guard.
    """

    def __init__(self, account):
        if not account.api_key or not account.api_secret:
            raise ExchangeGatewayError(f"У аккаунта '{account.name}' не заданы API-ключи.")
        if not account.is_testnet and not real_trading_allowed():
            raise ExchangeGatewayError(
                "Реальная торговля (не testnet) заблокирована. "
                "Установите LIVE_TRADING_CONFIRM=YES в .env, чтобы осознанно включить её."
            )

        exchange_class = getattr(ccxt, account.exchange_id, None)
        if exchange_class is None:
            raise ExchangeGatewayError(f"Биржа '{account.exchange_id}' не поддерживается CCXT.")

        config = {
            'apiKey': account.api_key,
            'secret': account.api_secret,
            'enableRateLimit': True,
            'options': {'defaultType': 'swap'},
        }
        if account.api_password:
            config['password'] = account.api_password

        self.account = account
        self._exchange_class = exchange_class
        self._base_config = {
            'apiKey': account.api_key,
            'secret': account.api_secret,
            'enableRateLimit': True,
        }
        if account.api_password:
            self._base_config['password'] = account.api_password

        self.exchange = exchange_class(config)
        self._spot_exchange = None
        if account.is_testnet:
            try:
                self.exchange.set_sandbox_mode(True)
            except Exception as e:
                logger.warning(f"[{account.exchange_id}] sandbox mode недоступен: {e}")

    def _get_spot_exchange(self):
        """
        Отдельный ленивый CCXT-клиент с defaultType='spot'.
        Нужен для парного Carry LIVE: на Binance Spot и Futures — разные API,
        а на Bybit UTA / OKX явный spot-клиент гарантирует маршрутизацию
        ордера в спотовый стакан.
        """
        if self._spot_exchange is None:
            spot_config = dict(self._base_config)
            spot_config['options'] = {'defaultType': 'spot'}
            spot = self._exchange_class(spot_config)
            if self.account.is_testnet:
                try:
                    spot.set_sandbox_mode(True)
                except Exception as e:
                    logger.warning(f"[{self.account.exchange_id}] spot sandbox mode недоступен: {e}")
            self._spot_exchange = spot
        return self._spot_exchange

    # ---------- Market data ----------

    def fetch_price(self, symbol: str) -> Decimal:
        ticker = self.exchange.fetch_ticker(symbol)
        price = ticker.get('last') or ticker.get('close')
        if not price:
            raise ExchangeGatewayError(f"Не удалось получить цену {symbol}")
        return Decimal(str(price))

    def fetch_spot_price(self, spot_symbol: str) -> Decimal:
        try:
            ticker = self._get_spot_exchange().fetch_ticker(spot_symbol)
        except ccxt.BaseError as e:
            raise ExchangeGatewayError(f"Не удалось получить spot-цену {spot_symbol}: {e}")
        price = ticker.get('last') or ticker.get('close')
        if not price:
            raise ExchangeGatewayError(f"Биржа не вернула spot-цену {spot_symbol}")
        return Decimal(str(price))

    def fetch_balance_usdt(self) -> Decimal | None:
        try:
            balance = self.exchange.fetch_balance()
            total = balance.get('total') or {}
            usdt = total.get('USDT')
            return Decimal(str(usdt)) if usdt is not None else None
        except Exception as e:
            logger.warning(f"[{self.account.exchange_id}] fetch_balance недоступен: {e}")
            return None

    def fetch_spot_asset_balance(self, asset: str) -> dict | None:
        """
        Возвращает {'free': Decimal, 'total': Decimal} по базовому активу (BTC/ETH)
        на спотовом кошельке. None — API недоступен (fail-closed).
        """
        asset = str(asset or '').upper()
        try:
            balance = self._get_spot_exchange().fetch_balance()
        except Exception as e:
            logger.warning(f"[{self.account.exchange_id}] spot fetch_balance недоступен: {e}")
            return None
        free_map = balance.get('free') or {}
        total_map = balance.get('total') or {}
        free_val = free_map.get(asset, 0)
        total_val = total_map.get(asset, free_val)
        try:
            return {
                'free': Decimal(str(free_val if free_val is not None else 0)),
                'total': Decimal(str(total_val if total_val is not None else 0)),
            }
        except (InvalidOperation, TypeError, ValueError):
            return None

    def set_leverage(self, symbol: str, leverage: int | Decimal) -> bool:
        """
        Устанавливает плечо на perp-символе. Ошибки вида 'not modified' / '110043'
        считаем успешными (плечо уже выставлено на бирже).
        """
        lev_int = max(1, int(Decimal(str(leverage))))
        if not hasattr(self.exchange, 'set_leverage'):
            return False
        try:
            self.exchange.set_leverage(lev_int, symbol)
            return True
        except ccxt.BaseError as e:
            msg = str(e).lower()
            if 'not modified' in msg or '110043' in msg or 'no need to change' in msg:
                return True
            raise ExchangeGatewayError(f"Не удалось установить плечо {lev_int}x для {symbol}: {e}")

    # ---------- Orders ----------

    def _order_side_for_entry(self, side: str) -> str:
        return 'buy' if side == 'LONG' else 'sell'

    def _order_side_for_close(self, side: str) -> str:
        return 'sell' if side == 'LONG' else 'buy'

    def amount_to_precision(self, symbol: str, amount: Decimal) -> Decimal:
        try:
            return Decimal(str(self.exchange.amount_to_precision(symbol, float(amount))))
        except (InvalidOperation, ValueError, ccxt.ExchangeError) as e:
            raise ExchangeGatewayError(f"Не удалось привести объем к точности биржи: {e}")

    def spot_amount_to_precision(self, spot_symbol: str, amount: Decimal) -> Decimal:
        try:
            spot = self._get_spot_exchange()
            return Decimal(str(spot.amount_to_precision(spot_symbol, float(amount))))
        except (InvalidOperation, ValueError, ccxt.ExchangeError) as e:
            raise ExchangeGatewayError(f"Не удалось привести spot-объем к точности биржи: {e}")

    def align_carry_quantity(self, spot_symbol: str, perp_symbol: str, raw_qty: Decimal) -> Decimal:
        """
        Выравнивает базовый объём carry под шаг количества ОБЕИХ ног (spot + perp),
        не превышая raw_qty.
        """
        q = Decimal(str(raw_qty))
        if q <= 0:
            return Decimal('0')
        spot_q = self.spot_amount_to_precision(spot_symbol, q)
        if spot_q > q:
            spot_q = q
        perp_q = self.amount_to_precision(perp_symbol, spot_q)
        if perp_q > spot_q:
            perp_q = spot_q
        final_q = self.spot_amount_to_precision(spot_symbol, perp_q)
        return min(final_q, perp_q)

    def _client_params(self, client_order_id: str | None) -> dict:
        """
        Идемпотентный ID ордера. CCXT понимает unified clientOrderId,
        но часть бирж требует свой ключ.
        """
        if not client_order_id:
            return {}
        params = {'clientOrderId': client_order_id}
        exchange_id = (self.account.exchange_id or '').lower()
        if exchange_id.startswith('bybit'):
            params['orderLinkId'] = client_order_id
        elif exchange_id.startswith('binance'):
            params['newClientOrderId'] = client_order_id
        elif exchange_id.startswith('okx'):
            params['clOrdId'] = client_order_id
        elif exchange_id.startswith('bitget'):
            params['clientOid'] = client_order_id
        elif exchange_id.startswith('kucoin'):
            params['clientOid'] = client_order_id
        return params

    @staticmethod
    def _extract_fill(order: dict, fallback_amount: Decimal, fallback_price: Decimal | None = None) -> dict:
        fill_price = order.get('average') or order.get('price') or fallback_price
        filled = order.get('filled')
        if filled is None or float(filled) <= 0:
            filled = fallback_amount
        fee_obj = order.get('fee') or {}
        fee_cost = fee_obj.get('cost')
        fee_currency = (fee_obj.get('currency') or '').upper()
        return {
            'id': order.get('id'),
            'price': Decimal(str(fill_price)) if fill_price else None,
            'filled': Decimal(str(filled)),
            'fee': Decimal(str(fee_cost)) if fee_cost is not None else None,
            'fee_currency': fee_currency,
            'raw': order,
        }

    def open_spot_market_buy(
        self, spot_symbol: str, amount: Decimal,
        price_hint: Decimal | None = None,
        client_order_id: str | None = None,
    ) -> dict:
        """
        Покупает базовый актив на споте по рынку.
        Передаёт price_hint, чтобы корректно работали биржи с требованием
        createMarketBuyOrderRequiresPrice (Bybit/OKX/KuCoin в CCXT).
        """
        spot = self._get_spot_exchange()
        params = self._client_params(client_order_id)
        price_arg = float(price_hint) if price_hint is not None else None
        try:
            order = spot.create_order(
                spot_symbol, 'market', 'buy', float(amount), price_arg, params or None,
            )
        except ccxt.BaseError as e:
            raise ExchangeGatewayError(f"Биржа отклонила покупку spot {spot_symbol}: {e}")

        fallback_price = price_hint
        if not (order.get('average') or order.get('price')) and fallback_price is None:
            try:
                fallback_price = self.fetch_spot_price(spot_symbol)
            except ExchangeGatewayError:
                fallback_price = None
        return self._extract_fill(order, amount, fallback_price)

    def close_spot_market_sell(
        self, spot_symbol: str, amount: Decimal,
        client_order_id: str | None = None,
    ) -> dict:
        """Продаёт базовый актив на споте по рынку."""
        spot = self._get_spot_exchange()
        params = self._client_params(client_order_id)
        try:
            order = spot.create_order(
                spot_symbol, 'market', 'sell', float(amount), None, params or None,
            )
        except ccxt.BaseError as e:
            raise ExchangeGatewayError(f"Биржа отклонила продажу spot {spot_symbol}: {e}")

        fallback_price = None
        if not (order.get('average') or order.get('price')):
            try:
                fallback_price = self.fetch_spot_price(spot_symbol)
            except ExchangeGatewayError:
                fallback_price = None
        return self._extract_fill(order, amount, fallback_price)

    def open_market_order(
        self, symbol: str, position_side: str, amount: Decimal,
        client_order_id: str | None = None,
    ) -> dict:
        params = self._client_params(client_order_id)
        try:
            order = self.exchange.create_order(
                symbol, 'market', self._order_side_for_entry(position_side),
                float(amount), None, params or None,
            )
        except ccxt.BaseError as e:
            raise ExchangeGatewayError(f"Биржа отклонила вход: {e}")

        fill_price = order.get('average') or order.get('price')
        if not fill_price:
            try:
                fill_price = self.fetch_price(symbol)
            except ExchangeGatewayError:
                fill_price = None
        filled = order.get('filled')
        fee_obj = order.get('fee') or {}
        fee = fee_obj.get('cost')
        return {
            'id': order.get('id'),
            'price': Decimal(str(fill_price)) if fill_price else None,
            'filled': Decimal(str(filled)) if filled is not None and float(filled) > 0 else Decimal(str(amount)),
            'fee': Decimal(str(fee)) if fee is not None else None,
            'fee_currency': (fee_obj.get('currency') or '').upper(),
            'raw': order,
        }

    def close_market_order(
        self, symbol: str, position_side: str, amount: Decimal,
        client_order_id: str | None = None,
    ) -> dict:
        params = {'reduceOnly': True}
        params.update(self._client_params(client_order_id))
        try:
            order = self.exchange.create_order(
                symbol, 'market', self._order_side_for_close(position_side), float(amount), None,
                params,
            )
        except ccxt.BaseError as e:
            raise ExchangeGatewayError(f"Биржа отклонила закрытие: {e}")

        fill_price = order.get('average') or order.get('price')
        filled = order.get('filled')
        fee_obj = order.get('fee') or {}
        fee = fee_obj.get('cost')
        return {
            'id': order.get('id'),
            'price': Decimal(str(fill_price)) if fill_price else None,
            'filled': Decimal(str(filled)) if filled is not None and float(filled) > 0 else Decimal(str(amount)),
            'fee': Decimal(str(fee)) if fee is not None else None,
            'fee_currency': (fee_obj.get('currency') or '').upper(),
            'raw': order,
        }

    def place_stop_order(
        self, symbol: str, position_side: str, amount: Decimal,
        stop_price: Decimal, client_order_id: str | None = None,
    ) -> dict:
        """
        Выставляет защитный stop-market ордер (reduceOnly) на бирже.
        Пробует унифицированные типы, НЕ откатывается в голый market
        (иначе стоп мог бы немедленно исполниться как маркет).
        """
        params = {'stopPrice': float(stop_price), 'reduceOnly': True}
        params.update(self._client_params(client_order_id))
        order_side = self._order_side_for_close(position_side)
        last_error = None
        for order_type in ('stop', 'stop_market', 'STOP_MARKET'):
            try:
                order = self.exchange.create_order(
                    symbol, order_type, order_side, float(amount), None, params,
                )
                if order and order.get('id'):
                    return {'id': order.get('id'), 'raw': order}
                last_error = ExchangeGatewayError(f"Биржа вернула ордер без id ({order_type})")
            except ccxt.BaseError as e:
                last_error = e
                continue
        raise ExchangeGatewayError(f"Не удалось выставить защитный стоп на бирже: {last_error}")

    def fetch_order_by_client_id(self, symbol: str, client_order_id: str) -> dict | None:
        """
        Ищет ордер по clientOrderId после таймаута/сетевой ошибки.
        Нужен, чтобы ретрай не открыл вторую позицию.
        """
        try:
            if hasattr(self.exchange, 'fetch_order'):
                try:
                    return self.exchange.fetch_order(None, symbol, {'clientOrderId': client_order_id})
                except ccxt.BaseError:
                    pass
            if hasattr(self.exchange, 'fetch_orders'):
                for order in self.exchange.fetch_orders(symbol, limit=50):
                    if str(order.get('clientOrderId')) == str(client_order_id):
                        return order
        except ccxt.BaseError as e:
            logger.warning(f"[{self.account.exchange_id}] Поиск ордера {client_order_id} не удался: {e}")
        return None

    def fetch_order(self, order_id: str, symbol: str, stop: bool = False) -> dict | None:
        """
        Возвращает ордер по exchange id. None — запрос не удался или ордер
        не найден. ``stop=True`` нужно для conditional/trigger-ордеров:
        Bybit без ``params.stop`` ищет только обычные ордера, а без
        ``acknowledged`` вообще отказывает в fetch_order.
        """
        exchange_id = str(getattr(self.account, 'exchange_id', '') or '').lower()
        attempts = []
        if exchange_id == 'bybit':
            params = {'acknowledged': True}
            if stop:
                params['stop'] = True
            attempts.append(params)
            if stop:
                attempts.append({'acknowledged': True})
        else:
            attempts.append({'stop': True} if stop else {})
            if stop:
                attempts.append({})

        last_error = None
        for params in attempts:
            try:
                return self.exchange.fetch_order(order_id, symbol, params)
            except Exception as e:
                last_error = e
                continue
        logger.warning(
            f"[{exchange_id}] fetch_order {order_id} не удался: {last_error}"
        )
        return None

    def fetch_open_orders(self, symbol: str | None = None) -> list[dict] | None:
        """
        Открытые ордера, включая conditional/stop, если биржа их поддерживает.
        None — API недоступен/не поддерживается; [] — ордеров нет. Это
        различие критично для reconciliation: пустой список не должен
        трактоваться как ошибка, а None не должен приводить к дублю стопа.
        """
        try:
            regular = self.exchange.fetch_open_orders(symbol)
        except Exception as e:
            logger.warning(
                f"[{self.account.exchange_id}] fetch_open_orders недоступен: {e}"
            )
            return None

        results = list(regular or [])
        # Bybit/Bitget and some others keep conditional stops in a separate
        # trigger-order bucket. Try the common CCXT parameters; unsupported
        # params are ignored. Deduplicate by exchange id.
        for params in ({'stop': True}, {'trigger': True}, {'orderFilter': 'StopOrder'}):
            try:
                extra = self.exchange.fetch_open_orders(symbol, params=params)
            except Exception:
                # Optional stop bucket: an exchange may reject unknown params.
                continue
            if extra:
                results.extend(extra)

        deduped = {}
        for order in results:
            key = str(order.get('id') or '')
            if key:
                deduped[key] = order
            else:
                deduped[f"anon-{len(deduped)}"] = order
        return list(deduped.values())

    def fetch_my_trades(
        self, symbol: str, since: int | None = None, limit: int = 100,
    ) -> list[dict] | None:
        """Личные филлы по символу. None — API недоступен/не поддерживается."""
        try:
            if not hasattr(self.exchange, 'fetch_my_trades'):
                return None
            return self.exchange.fetch_my_trades(symbol, since=since, limit=limit)
        except ccxt.BaseError as e:
            logger.warning(
                f"[{self.account.exchange_id}] fetch_my_trades недоступен: {e}"
            )
            return None

    def cancel_order(self, symbol: str, order_id: str) -> bool:
        try:
            self.exchange.cancel_order(order_id, symbol)
            return True
        except ccxt.BaseError as e:
            logger.warning(f"[{self.account.exchange_id}] Не удалось отменить ордер {order_id}: {e}")
            return False

    def cancel_all_orders(self, symbol: str | None = None) -> int:
        """Отменяет все открытые ордера (по символу или все, если биржа умеет)."""
        cancelled = 0
        try:
            if symbol is None and hasattr(self.exchange, 'cancel_all_orders'):
                try:
                    self.exchange.cancel_all_orders()
                    return 1
                except ccxt.BaseError:
                    pass
            orders = self.exchange.fetch_open_orders(symbol)
            for order in orders:
                if order.get('id') and self.cancel_order(order.get('symbol') or symbol, order['id']):
                    cancelled += 1
        except ccxt.BaseError as e:
            logger.warning(f"[{self.account.exchange_id}] cancel_all_orders: {e}")
        return cancelled

    @staticmethod
    def _position_is_open(raw_position: dict) -> bool:
        contracts = raw_position.get('contracts')
        if contracts is None:
            info = raw_position.get('info') or {}
            contracts = info.get('size') or info.get('positionAmt') or info.get('pos')
        try:
            return contracts is not None and abs(float(contracts)) > 0
        except (TypeError, ValueError):
            return False

    def fetch_open_positions(self) -> list[dict] | None:
        """
        Все открытые позиции аккаунта. None — API недоступен (НЕ «позиций нет»).
        """
        try:
            positions = self.exchange.fetch_positions()
        except ccxt.BaseError as e:
            logger.warning(f"[{self.account.exchange_id}] fetch_positions недоступен: {e}")
            return None
        return [p for p in positions if self._position_is_open(p)]

    def position_state(self, symbol: str) -> bool | None:
        """
        True/False — подтверждённое состояние; None — проверить не удалось.

        Сначала запрашиваем все позиции (надёжнее для hedge-режима и разных
        форматов symbol), затем — точечно по символу как fallback.
        """
        positions = self.fetch_open_positions()
        if positions is None:
            return None
        base = symbol.split('/')[0].upper()
        for p in positions:
            p_symbol = str(p.get('symbol') or '')
            if p_symbol == symbol or p_symbol.split('/')[0].upper() == base:
                return True
        return False

    def has_open_position(self, symbol: str) -> bool | None:
        """Совместимый алиас для reconciliation."""
        return self.position_state(symbol)

    def get_perp_position(self, symbol: str) -> dict | None:
        """
        Возвращает нормализованный словарь открытой perp-позиции по символу:
        {'contracts': Decimal, 'side': 'LONG'|'SHORT'|'', 'raw': dict}.
        Пустой словарь {} — биржа подтвердила, что позиции нет.
        None — API недоступен (fail-closed).
        """
        positions = self.fetch_open_positions()
        if positions is None:
            return None
        base = symbol.split('/')[0].upper()
        for p in positions:
            p_symbol = str(p.get('symbol') or '')
            if p_symbol == symbol or p_symbol.split('/')[0].upper() == base:
                contracts = p.get('contracts')
                if contracts is None:
                    info = p.get('info') or {}
                    contracts = info.get('size') or info.get('positionAmt') or info.get('pos') or 0
                try:
                    qty = abs(Decimal(str(contracts)))
                except (InvalidOperation, TypeError, ValueError):
                    qty = Decimal('0')
                side = str(p.get('side') or '').upper()
                if not side:
                    try:
                        side = 'SHORT' if Decimal(str(contracts)) < 0 else 'LONG'
                    except (InvalidOperation, TypeError, ValueError):
                        side = ''
                return {'contracts': qty, 'side': side, 'raw': p}
        return {}

